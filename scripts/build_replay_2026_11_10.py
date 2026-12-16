"""Build the 2026-11-10 ET-close offline replay and evidence-contribution tables.

This script is intentionally pure-offline and never reads the later outcome
record. The replay is a retrospective analysis using a pre-listing information
snapshot, not a timestamped live forecast. It writes only under
`data/replay/2026-11-10/` and leaves `data/processed/forecast.json` untouched.
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
import math
from dataclasses import asdict
from pathlib import Path

import numpy as np

from analyze_term_structure import isotonic_probabilities
from calibrate_model import market_cdf_fn
from model_core import Params, SimResult, blend_logodds, simulate
from project_config import ROOT, SEED, cutoff_utc, market_deadline


AS_OF = dt.date(2026, 11, 10)
TARGET_DATE = dt.date(2026, 12, 15)
TARGET_LABEL = "December 15, 2026"
N_PATHS = 400_000
MODEL_WEIGHT = 0.35
# Pre-listing dates named in the 11/10 evidence; these are not outcome inputs.
REPORTED_TARGET_DATES = (dt.date(2026, 11, 19), dt.date(2026, 11, 20))
MAIN_FORECAST_SHA256 = "7263a81a0580a353a952cbc7f634082fefbff3e9959d81902a49da242ce62d3f"

RAW_DIR = ROOT / "data" / "raw" / "backfill" / AS_OF.isoformat()
OUT_DIR = ROOT / "data" / "replay" / AS_OF.isoformat()
SOURCES_PATH = OUT_DIR / "sources.json"

FORBIDDEN_OUTCOME_MARKERS = (
    "oversubscribed",
    "prices initial public offering",
    "raises $81",
    "raises record",
    "close up 17",
    "first-day",
    "begins trading",
    "debuts on wall street",
)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def json_default(value):
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    raise TypeError(f"Not JSON serializable: {type(value)!r}")


def write_json(path: Path, payload) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=json_default) + "\n",
        encoding="utf-8",
    )


def write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        raise ValueError(f"Cannot write empty CSV: {path}")
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def params_as_dict(params: Params) -> dict:
    raw = asdict(params)
    return {
        k: (v.isoformat() if isinstance(v, (dt.date, dt.datetime)) else list(v) if isinstance(v, tuple) else v)
        for k, v in raw.items()
    }


def load_snapshot() -> tuple[list[dict], dict]:
    snap_path = RAW_DIR / "snapshot.csv"
    manifest_path = RAW_DIR / "manifest.json"
    if not snap_path.exists() or not manifest_path.exists():
        raise FileNotFoundError(f"Missing 2026-11-10 backfill files under {RAW_DIR}")
    with snap_path.open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not rows:
        raise ValueError("Empty replay snapshot")
    if manifest.get("as_of") != AS_OF.isoformat():
        raise ValueError("Replay manifest as_of mismatch")
    cutoff = cutoff_utc(AS_OF)
    if dt.datetime.fromisoformat(manifest["cutoff_utc_exclusive"]) != cutoff:
        raise ValueError("Replay manifest cutoff mismatch")
    for row in rows:
        quote = dt.datetime.fromisoformat(row["quote_utc"].replace("Z", "+00:00"))
        if quote >= cutoff:
            raise ValueError(f"Future quote leakage: {row['slug']} at {quote}")
    return rows, manifest


def build_term_structure(rows: list[dict]) -> list[dict]:
    ordered = sorted(rows, key=lambda row: market_deadline(row))
    raw_prices = [float(row["yes_price"]) for row in ordered]
    adjusted = isotonic_probabilities(raw_prices)
    if any(not 0 <= p <= 1 for p in adjusted):
        raise ValueError("PAVA probability outside [0, 1]")
    if any(a > b for a, b in zip(adjusted, adjusted[1:])):
        raise ValueError("PAVA CDF is not monotone")
    out = []
    for row, raw, p in zip(ordered, raw_prices, adjusted):
        out.append(
            {
                "deadline": row["deadline"],
                "slug": row["slug"],
                "end_date": market_deadline(row).isoformat(),
                "as_of": AS_OF.isoformat(),
                "quote_utc": row["quote_utc"],
                "quote_source": row.get("quote_source", ""),
                "raw_yes_price": raw,
                "yes_price": p,
                "monotonic_adjustment_pp": round((p - raw) * 100, 6),
                "implied_prob_pct": round(p * 100, 2),
                "closed": row.get("closed", ""),
            }
        )
    return out


def linear_quantile(pts: list[tuple[dt.date, float]], q: float) -> str | None:
    for (d0, p0), (d1, p1) in zip(pts, pts[1:]):
        if p0 <= q <= p1 and p1 > p0:
            days = round((d1 - d0).days * (q - p0) / (p1 - p0))
            return (d0 + dt.timedelta(days=days)).isoformat()
    return None


def validate_sources() -> dict:
    if not SOURCES_PATH.exists():
        raise FileNotFoundError(f"Missing replay evidence file: {SOURCES_PATH}")
    payload = json.loads(SOURCES_PATH.read_text(encoding="utf-8"))
    cutoff = cutoff_utc(AS_OF)
    sources = payload.get("sources") or []
    if len(sources) < 10:
        raise ValueError("Replay evidence list is unexpectedly small")
    ids = set()
    for source in sources:
        sid = source["id"]
        if sid in ids:
            raise ValueError(f"Duplicate source id: {sid}")
        ids.add(sid)
        published = dt.date.fromisoformat(source["published_date"])
        if published > AS_OF:
            raise ValueError(f"Future evidence leakage: {sid} on {published}")
        if source.get("published_utc"):
            stamp = dt.datetime.fromisoformat(source["published_utc"].replace("Z", "+00:00"))
            if stamp >= cutoff:
                raise ValueError(f"Future timestamp leakage: {sid} at {stamp}")
        haystack = f"{source.get('title', '')} {source.get('facts', '')}".lower()
        for marker in FORBIDDEN_OUTCOME_MARKERS:
            if marker in haystack:
                raise ValueError(f"Outcome-language leakage in {sid}: {marker}")
    return payload


def variant_specs() -> list[dict]:
    return [
        {
            "id": "V0",
            "label": "10/14 主预测基线",
            "evidence_added": "无（10/14 信息集）",
            "parameter_change": "Params() 默认参数",
            "added_source_ids": [],
            "params": Params(label="baseline"),
        },
        {
            "id": "V1",
            "label": "公开 S-1",
            "evidence_added": "10/26 NPR、Axios、PBS：公开递交 S-1",
            "parameter_change": "stall_prob 0.12 → 0.09",
            "added_source_ids": [
                "npr_s1_filing_20261026",
                "axios_s1_filing_20261026",
                "pbs_s1_filing_20261026",
            ],
            "params": Params(stall_prob=0.09, label="V1_public_s1"),
        },
        {
            "id": "V2",
            "label": "路演正式启动",
            "evidence_added": "10/27 时间预期、11/9 推进报道、11/10 官方启动路演",
            "parameter_change": "investor_day=11/10；gap=(0,0,1)；stall_prob=0.09",
            "added_source_ids": [
                "yahoo_timing_20261027",
                "wsj_push_ahead_20261109",
                "anthropic_roadshow_20261110",
            ],
            "params": Params(
                investor_day=AS_OF,
                gap=(0.0, 0.0, 1.0),
                stall_prob=0.09,
                label="V2_roadshow_launch",
            ),
        },
        {
            "id": "V3",
            "label": "定价区间与目标挂牌日",
            "evidence_added": "11/10 定价区间 $70–$78、估值报道及目标挂牌日 11/19–11/20",
            "parameter_change": "roadshow=(7,8,10)；listing_lag=(1,1,2)；slip_share=0.10；slip=(3,7,14)；stall_prob=0.09",
            "added_source_ids": [
                "cnbc_price_range_20261110",
                "wsj_valuation_20261110",
                "nyt_valuation_20261110",
                "yahoo_debut_window_20261110",
            ],
            "params": Params(
                investor_day=AS_OF,
                gap=(0.0, 0.0, 1.0),
                roadshow=(7.0, 8.0, 10.0),
                listing_lag=(1.0, 1.0, 2.0),
                slip_share=0.10,
                slip=(3.0, 7.0, 14.0),
                stall_prob=0.09,
                label="V3_price_range_target_date",
            ),
        },
        {
            "id": "V4",
            "label": "形成完成信心",
            "evidence_added": "无新增独立事件；将 V2–V3 同日证据反映为完成信心",
            "parameter_change": "stall_prob 0.09 → 0.05（其余同 V3）",
            "added_source_ids": [],
            "params": Params(
                investor_day=AS_OF,
                gap=(0.0, 0.0, 1.0),
                roadshow=(7.0, 8.0, 10.0),
                listing_lag=(1.0, 1.0, 2.0),
                slip_share=0.10,
                slip=(3.0, 7.0, 14.0),
                stall_prob=0.05,
                label="V4_completion_confidence",
            ),
        },
    ]


def probability_mass_partition(sim: SimResult) -> list[float]:
    bounds = [
        AS_OF,
        dt.date(2026, 11, 16),
        dt.date(2026, 12, 1),
        dt.date(2026, 12, 16),
        dt.date(2027, 1, 1),
    ]
    masses = [sim.bucket(a, b) for a, b in zip(bounds, bounds[1:])]
    masses.append(sim.bucket(bounds[-1]))
    return masses


def simulate_variants() -> tuple[list[dict], dict[str, SimResult]]:
    specs = variant_specs()
    results: dict[str, SimResult] = {}
    variants: list[dict] = []
    cumulative_sources: list[str] = []
    nov19, nov20, nov21 = REPORTED_TARGET_DATES[0], REPORTED_TARGET_DATES[1], dt.date(
        2026, 11, 21
    )
    for spec in specs:
        sim = simulate(spec["params"], N_PATHS, SEED)
        results[spec["id"]] = sim
        mass = probability_mass_partition(sim)
        if not math.isclose(sum(mass), 1.0, rel_tol=0.0, abs_tol=1e-12):
            raise ValueError(f"{spec['id']} probability mass does not sum to 1")
        cumulative_sources.extend(spec["added_source_ids"])
        quantiles = sim.quantiles((0.25, 0.5, 0.75))
        p_target = sim.cdf(TARGET_DATE)
        variants.append(
            {
                "id": spec["id"],
                "label": spec["label"],
                "evidence_added": spec["evidence_added"],
                "parameter_change": spec["parameter_change"],
                "added_source_ids": spec["added_source_ids"],
                "cumulative_source_ids": list(cumulative_sources),
                "params": params_as_dict(spec["params"]),
                "metrics": {
                    "p_by_target_2026_12_15": p_target,
                    "p_by_2026_11_19": sim.cdf(nov19),
                    "p_by_2026_11_20": sim.cdf(nov20),
                    "p_on_2026_11_19": sim.bucket(nov19, nov20),
                    "p_on_2026_11_20": sim.bucket(nov20, nov21),
                    "p_on_2026_11_19_or_11_20": sim.bucket(nov19, nov21),
                    "p_stall": sim.p_stall,
                    "conditional_median_listing_date": quantiles["p50"],
                    "conditional_quantiles": quantiles,
                    "monte_carlo_standard_error_target": math.sqrt(
                        p_target * (1 - p_target) / sim.n_paths
                    ),
                    "probability_mass_partition": mass,
                },
            }
        )
    return variants, results


def build_contributions(variants: list[dict]) -> list[dict]:
    rows: list[dict] = []
    by_id = {v["id"]: v for v in variants}
    steps = [
        ("V0", "V1", "10/26 公开 S-1"),
        ("V1", "V2", "10/27 时间预期 + 11/9 推进 + 11/10 官方路演启动"),
        ("V2", "V3", "11/10 定价区间与目标挂牌日 11/19–11/20"),
        ("V3", "V4", "同日证据形成的完成信心（无新增独立事件）"),
    ]
    for prev_id, curr_id, evidence in steps:
        prev, curr = by_id[prev_id]["metrics"], by_id[curr_id]["metrics"]
        prev_median = dt.date.fromisoformat(prev["conditional_median_listing_date"])
        curr_median = dt.date.fromisoformat(curr["conditional_median_listing_date"])
        rows.append(
            {
                "step": f"{prev_id}→{curr_id}",
                "evidence": evidence,
                "p_by_2026_12_15_before": prev["p_by_target_2026_12_15"],
                "p_by_2026_12_15_after": curr["p_by_target_2026_12_15"],
                "delta_p_by_2026_12_15_pp": (
                    curr["p_by_target_2026_12_15"] - prev["p_by_target_2026_12_15"]
                )
                * 100,
                "p_by_2026_11_19_before": prev["p_by_2026_11_19"],
                "p_by_2026_11_19_after": curr["p_by_2026_11_19"],
                "delta_p_by_2026_11_19_pp": (
                    curr["p_by_2026_11_19"] - prev["p_by_2026_11_19"]
                )
                * 100,
                "p_on_2026_11_19_before": prev["p_on_2026_11_19"],
                "p_on_2026_11_19_after": curr["p_on_2026_11_19"],
                "delta_p_on_2026_11_19_pp": (
                    curr["p_on_2026_11_19"] - prev["p_on_2026_11_19"]
                )
                * 100,
                "delta_p_on_2026_11_19_or_11_20_pp": (
                    curr["p_on_2026_11_19_or_11_20"]
                    - prev["p_on_2026_11_19_or_11_20"]
                )
                * 100,
                "median_before": prev["conditional_median_listing_date"],
                "median_after": curr["conditional_median_listing_date"],
                "median_shift_days": (curr_median - prev_median).days,
            }
        )
    return rows


def build_histories(
    results: dict[str, SimResult], market_cdf
) -> tuple[list[dict], list[dict]]:
    per_variant: dict[str, dict[dt.date, float]] = {}
    all_dates: set[dt.date] = set()
    for vid, sim in results.items():
        counts = np.bincount(sim.offset[~sim.stall])
        probs: dict[dt.date, float] = {}
        for offset, count in enumerate(counts):
            if count:
                day = sim.params.investor_day + dt.timedelta(days=int(offset))
                probs[day] = int(count) / sim.n_paths
                all_dates.add(day)
        per_variant[vid] = probs
    dates = sorted(all_dates)
    hist_rows = []
    for day in dates:
        row = {"date": day.isoformat()}
        for vid in results:
            row[vid] = per_variant[vid].get(day, 0.0)
        hist_rows.append(row)

    start, end = dt.date(2026, 10, 14), dt.date(2026, 12, 31)
    curve_rows = []
    day = start
    while day <= end:
        row = {"date": day.isoformat(), "market_cdf_pava_linear": market_cdf(day)}
        for vid, sim in results.items():
            row[f"{vid}_cdf"] = sim.cdf(day)
        curve_rows.append(row)
        day += dt.timedelta(days=1)
    return hist_rows, curve_rows


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    raw_rows, manifest = load_snapshot()
    sources_payload = validate_sources()
    term_rows = build_term_structure(raw_rows)
    cutoff = cutoff_utc(AS_OF)

    end = {row["deadline"]: dt.date.fromisoformat(row["end_date"]) for row in term_rows}
    px = {row["deadline"]: float(row["yes_price"]) for row in term_rows}
    if TARGET_LABEL not in end:
        raise ValueError("Missing 12/15 target node in 11/10 snapshot")
    pts = [(AS_OF, 0.0)] + sorted(
        (end[label], px[label]) for label in end if end[label] > AS_OF
    )
    market_cdf, _ = market_cdf_fn(end, px, AS_OF)
    market_p = px[TARGET_LABEL]
    raw_target = next(
        row["raw_yes_price"] for row in term_rows if row["deadline"] == TARGET_LABEL
    )
    market_quantiles = {
        f"p{int(q * 100)}": linear_quantile(pts, q) for q in (0.25, 0.5, 0.75)
    }
    if market_quantiles != {
        "p25": "2026-11-19",
        "p50": "2026-11-23",
        "p75": "2026-11-27",
    }:
        raise ValueError(f"Unexpected market implied dates: {market_quantiles}")

    variants, results = simulate_variants()
    contributions = build_contributions(variants)
    hist_rows, curve_rows = build_histories(results, market_cdf)

    v4 = variants[-1]
    v4_p = v4["metrics"]["p_by_target_2026_12_15"]
    final_p = blend_logodds(v4_p, market_p, MODEL_WEIGHT)
    main_fc_path = ROOT / "data" / "processed" / "forecast.json"
    main_hash_before = sha256(main_fc_path)
    if main_hash_before != MAIN_FORECAST_SHA256:
        raise ValueError("Main forecast hash differs from the frozen baseline")
    main_fc = json.loads(main_fc_path.read_text(encoding="utf-8"))
    v0_p = variants[0]["metrics"]["p_by_target_2026_12_15"]
    if not math.isclose(
        v0_p, main_fc["evidence_model"]["p_by_target"], rel_tol=0.0, abs_tol=1e-12
    ):
        raise ValueError("Replay V0 does not reproduce the 10/14 evidence model")

    write_csv(OUT_DIR / "market_term_structure.csv", term_rows)
    write_csv(OUT_DIR / "listing_date_hist.csv", hist_rows)
    write_csv(OUT_DIR / "cdf_curves.csv", curve_rows)
    write_csv(OUT_DIR / "contribution.csv", contributions)

    replay_variants = {
        "schema_version": 1,
        "as_of": AS_OF.isoformat(),
        "information_cutoff_utc_exclusive": cutoff.isoformat(),
        "status": "retrospective_offline_replay_not_live_forecast",
        "target_question": "Anthropic是否在2026-12-15美东时间23:59前挂牌并开放交易？",
        "target_date": TARGET_DATE.isoformat(),
        "seed": SEED,
        "n_paths": N_PATHS,
        "model_weight": MODEL_WEIGHT,
        "reported_target_dates": [d.isoformat() for d in REPORTED_TARGET_DATES],
        "reported_target_dates_note": "11/19 与 11/20 是 11/10 判前报道中的目标挂牌日，不是结果输入。",
        "market": {
            "p_by_target_pava": market_p,
            "p_by_target_raw": raw_target,
            "market_implied_linear_quantiles": market_quantiles,
            "pava_note": "12/15 与 12/31 原始报价轻微倒挂；分析采用等权 PAVA，原始价格保留在表中。",
        },
        "variants": variants,
        "contributions": contributions,
        "final": {
            "method": "heuristic_logodds_pool_same_as_main_forecast",
            "model_weight": MODEL_WEIGHT,
            "evidence_p_v4": v4_p,
            "market_p_pava": market_p,
            "p_final": final_p,
            "edge_vs_market_pp": (final_p - market_p) * 100,
            "call": "Yes" if final_p >= 0.5 else "No",
            "independence_assumed": False,
        },
        "methodology_note": "V0–V4 是固定顺序的累计消融/顺序分解，不是 Shapley 值，也不是因果效应估计；参数变化是证据驱动的主观结构化假设，未拟合实际挂牌日。",
        "limitations": [
            "这是事后进行的离线回放；虽然只使用 11/10 判前证据，但不是当时实时发布的预测。",
            "媒体目标日期、定价区间与报道不等于挂牌完成；模型保留失败和延期分支。",
            "新增参数是研究者对证据的结构化编码，没有用历史 IPO 样本估计似然比。",
            "未为命中实际挂牌日反向调参；单一事件也不能验证概率校准性。",
        ],
    }
    write_json(OUT_DIR / "replay_variants.json", replay_variants)

    forecast = {
        "schema_version": 1,
        "as_of": AS_OF.isoformat(),
        "information_cutoff_utc_exclusive": cutoff.isoformat(),
        "generated_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "target_question": replay_variants["target_question"],
        "target_date": TARGET_DATE.isoformat(),
        "status": "retrospective_offline_replay_not_live_forecast",
        "provenance": {
            "seed": SEED,
            "paths": N_PATHS,
            "snapshot_sha256": sha256(RAW_DIR / "snapshot.csv"),
            "manifest_sha256": sha256(RAW_DIR / "manifest.json"),
            "sources_sha256": sha256(SOURCES_PATH),
            "main_forecast_path": "data/processed/forecast.json",
            "main_forecast_sha256": main_hash_before,
            "main_forecast_untouched": True,
            "outcome_record_read": False,
        },
        "market": {
            "polymarket_event": "anthropic-ipo-by / december-15-2026",
            "raw_yes_price": raw_target,
            "yes_price_pava": market_p,
            "quote_utc": next(
                row["quote_utc"] for row in term_rows if row["deadline"] == TARGET_LABEL
            ),
            "quote_source": next(
                row["quote_source"] for row in term_rows if row["deadline"] == TARGET_LABEL
            ),
            "historical_liquidity_available": False,
            "implied_linear_quantiles": market_quantiles,
            "term_structure_csv": "data/replay/2026-11-10/market_term_structure.csv",
        },
        "evidence_model": {
            "version": "V4",
            "p_by_target": v4_p,
            "params": v4["params"],
            "monte_carlo_standard_error": v4["metrics"]["monte_carlo_standard_error_target"],
            "p_by_2026_11_19": v4["metrics"]["p_by_2026_11_19"],
            "p_on_2026_11_19": v4["metrics"]["p_on_2026_11_19"],
            "p_on_2026_11_19_or_11_20": v4["metrics"]["p_on_2026_11_19_or_11_20"],
            "conditional_quantiles": v4["metrics"]["conditional_quantiles"],
            "note": "V4 是判前证据驱动的结构化情景；非历史 IPO 拟合，也没有读取挂牌结果。",
        },
        "final": replay_variants["final"],
        "sources_path": "data/replay/2026-11-10/sources.json",
        "sources_count": len(sources_payload["sources"]),
        "variants_path": "data/replay/2026-11-10/replay_variants.json",
        "limitations": replay_variants["limitations"],
    }
    write_json(OUT_DIR / "forecast.json", forecast)

    main_hash_after = sha256(main_fc_path)
    checks = {
        "all_checks_passed": True,
        "as_of": AS_OF.isoformat(),
        "information_cutoff_utc_exclusive": cutoff.isoformat(),
        "checks": [
            {
                "id": "snapshot_quotes_strictly_before_cutoff",
                "passed": all(
                    dt.datetime.fromisoformat(row["quote_utc"].replace("Z", "+00:00"))
                    < cutoff
                    for row in raw_rows
                ),
                "quote_utc_values": sorted({row["quote_utc"] for row in raw_rows}),
            },
            {
                "id": "sources_not_after_information_date",
                "passed": all(
                    dt.date.fromisoformat(source["published_date"]) <= AS_OF
                    for source in sources_payload["sources"]
                ),
                "source_count": len(sources_payload["sources"]),
                "max_published_date": max(
                    source["published_date"] for source in sources_payload["sources"]
                ),
            },
            {
                "id": "pava_monotone_and_bounded",
                "passed": all(
                    0 <= float(row["yes_price"]) <= 1 for row in term_rows
                )
                and all(
                    float(a["yes_price"]) <= float(b["yes_price"])
                    for a, b in zip(term_rows, term_rows[1:])
                ),
                "raw_target_price": raw_target,
                "pava_target_price": market_p,
            },
            {
                "id": "variant_probability_mass_conserved",
                "passed": all(
                    math.isclose(
                        sum(v["metrics"]["probability_mass_partition"]),
                        1.0,
                        abs_tol=1e-12,
                    )
                    for v in variants
                ),
            },
            {
                "id": "v0_reproduces_main_evidence_model",
                "passed": math.isclose(
                    v0_p, main_fc["evidence_model"]["p_by_target"], abs_tol=1e-12
                ),
                "v0_p": v0_p,
                "main_evidence_p": main_fc["evidence_model"]["p_by_target"],
            },
            {
                "id": "main_forecast_sha256_unchanged",
                "passed": main_hash_before == main_hash_after == MAIN_FORECAST_SHA256,
                "expected": MAIN_FORECAST_SHA256,
                "before": main_hash_before,
                "after": main_hash_after,
            },
        ],
    }
    if not all(check["passed"] for check in checks["checks"]):
        raise ValueError("Replay integrity check failed")
    write_json(OUT_DIR / "checks.json", checks)

    print(
        "replay as_of=2026-11-10 "
        f"market={market_p:.4%} V4={v4_p:.4%} final={final_p:.4%} "
        f"P(<=11/19,V4)={v4['metrics']['p_by_2026_11_19']:.4%} "
        f"P(11/19 or 11/20,V4)={v4['metrics']['p_on_2026_11_19_or_11_20']:.4%}"
    )


if __name__ == "__main__":
    main()
