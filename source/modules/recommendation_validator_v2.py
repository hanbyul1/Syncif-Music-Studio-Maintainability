import argparse
import csv
import json
import sqlite3
import time
from pathlib import Path

import numpy as np
from scipy.stats import rankdata
from scipy.special import ndtr
from tqdm import tqdm

import similarity_engine as v1
import similarity_engine_v2 as v2


ROOT = Path(__file__).resolve().parent.parent
DB_PATH = v2.DB_PATH

VALIDATOR_VERSION = "2.0.0"

COMPONENTS = v2.COMPONENTS

NEIGHBOR_COUNTS = (1, 3, 5, 10, 20)

NORMALIZATIONS = (
    "raw",
    "percentile",
    "standardized"
)

MISSING_POLICIES = (
    "available",
    "neutral"
)


def weights(**kwargs):
    return {
        name: float(kwargs.get(name, 0.0))
        for name in COMPONENTS
    }


WEIGHT_CONFIGURATIONS = {
    "A01_Acoustic": weights(
        acoustic=1.0
    ),

    "A02_CLAP_Full": weights(
        clap_full=1.0
    ),

    "A03_CLAP_Core": weights(
        clap_core=1.0
    ),

    "A04_CLAP_Segment": weights(
        clap_segment=1.0
    ),

    "A05_Style": weights(
        style=1.0
    ),

    "A06_Content": weights(
        content=1.0
    ),

    "B01_CLAP_Full_Core": weights(
        clap_full=0.5,
        clap_core=0.5
    ),

    "B02_CLAP_Core_Segment": weights(
        clap_core=0.5,
        clap_segment=0.5
    ),

    "B03_CLAP_All": weights(
        clap_full=1/3,
        clap_core=1/3,
        clap_segment=1/3
    ),

    "B04_CLAP_Core_Heavy": weights(
        clap_full=0.2,
        clap_core=0.6,
        clap_segment=0.2
    ),

    "B05_CLAP_Segment_Heavy": weights(
        clap_full=0.2,
        clap_core=0.2,
        clap_segment=0.6
    ),

    "C01_Acoustic_CLAP_Core": weights(
        acoustic=0.5,
        clap_core=0.5
    ),

    "C02_Acoustic_CLAP_Segment": weights(
        acoustic=0.5,
        clap_segment=0.5
    ),

    "C03_Acoustic20_CLAP80": weights(
        acoustic=0.2,
        clap_full=0.2,
        clap_core=0.3,
        clap_segment=0.3
    ),

    "C04_Acoustic40_CLAP60": weights(
        acoustic=0.4,
        clap_full=0.2,
        clap_core=0.2,
        clap_segment=0.2
    ),

    "C05_Acoustic60_CLAP40": weights(
        acoustic=0.6,
        clap_full=0.1,
        clap_core=0.15,
        clap_segment=0.15
    ),

    "D01_CLAP_Content": weights(
        clap_full=0.2,
        clap_core=0.3,
        clap_segment=0.3,
        content=0.2
    ),

    "D02_CLAP_Style": weights(
        clap_full=0.2,
        clap_core=0.3,
        clap_segment=0.3,
        style=0.2
    ),

    "D03_CLAP_Text": weights(
        clap_full=0.2,
        clap_core=0.3,
        clap_segment=0.3,
        style=0.1,
        content=0.1
    ),

    "D04_Core_Content_Equal": weights(
        clap_core=0.5,
        content=0.5
    ),

    "D05_Segment_Content_Equal": weights(
        clap_segment=0.5,
        content=0.5
    ),

    "E01_V2_Default": weights(
        **v2.DEFAULT_WEIGHTS
    ),

    "E02_Audio80_Text20": weights(
        acoustic=0.2,
        clap_full=0.15,
        clap_core=0.25,
        clap_segment=0.2,
        style=0.1,
        content=0.1
    ),

    "E03_Audio60_Text40": weights(
        acoustic=0.15,
        clap_full=0.15,
        clap_core=0.15,
        clap_segment=0.15,
        style=0.1,
        content=0.3
    ),

    "E04_Audio50_Content50": weights(
        acoustic=0.1,
        clap_full=0.1,
        clap_core=0.15,
        clap_segment=0.15,
        content=0.5
    ),

    "E05_Audio30_Content70": weights(
        acoustic=0.1,
        clap_full=0.05,
        clap_core=0.1,
        clap_segment=0.05,
        content=0.7
    ),

    "F01_V1_Default": weights(
        acoustic=0.6,
        style=0.3,
        content=0.1
    ),

    "F02_V1_Audio90_Style10": weights(
        acoustic=0.9,
        style=0.1
    ),

    "F03_V1_Audio80_Style20": weights(
        acoustic=0.8,
        style=0.2
    ),

    "F04_V1_Audio70_Style30": weights(
        acoustic=0.7,
        style=0.3
    )
}


def normalize_matrix(matrix, method):
    matrix = np.asarray(
        matrix,
        dtype=np.float64
    )

    result = matrix.copy()

    n = len(matrix)

    off_diagonal = ~np.eye(
        n,
        dtype=bool
    )

    valid = (
        np.isfinite(matrix)
        & off_diagonal
    )

    values = matrix[valid]

    if not values.size:
        return result

    if method == "raw":
        return result

    if method == "percentile":
        # Empirical percentile with average ranks for ties.
        ranks = rankdata(
            values,
            method="average"
        )

        result[valid] = (
            ranks - 0.5
        ) / len(values)

    elif method == "standardized":
        mean = values.mean()
        std = values.std()

        if std <= 1e-12:
            result[valid] = 0.5
        else:
            z = (values - mean) / std

            # Map standardized scores to [0, 1].
            result[valid] = ndtr(z)

    else:
        raise ValueError(
            f"Unknown normalization: {method}"
        )

    diagonal = np.diag(matrix)

    for i, value in enumerate(diagonal):
        if np.isfinite(value):
            result[i, i] = 1.0

    return result


def prepare_matrices(
    matrices,
    normalization,
    missing_policy
):
    prepared = {}

    for name, matrix in matrices.items():
        result = normalize_matrix(
            matrix,
            normalization
        )

        if missing_policy == "neutral":
            off_diagonal = ~np.eye(
                len(result),
                dtype=bool
            )

            valid = (
                np.isfinite(result)
                & off_diagonal
            )

            values = result[valid]

            if values.size:
                neutral = float(values.mean())

                result[
                    ~np.isfinite(result)
                ] = neutral

        elif missing_policy != "available":
            raise ValueError(
                f"Unknown missing policy: "
                f"{missing_policy}"
            )

        prepared[name] = result

    return prepared


def evaluate(
    combined,
    reference_indices,
    unselected_indices,
    neighbors
):
    folds = []

    for held_out in reference_indices:
        training = [
            i for i in reference_indices
            if i != held_out
        ]

        candidates = sorted(
            unselected_indices + [held_out]
        )

        ranked = v2.rank_candidates(
            combined,
            training,
            candidates,
            neighbors=neighbors
        )

        held_result = next(
            item for item in ranked
            if item["index"] == held_out
        )

        scored_candidates = sum(
            item["score"] is not None
            for item in ranked
        )

        if held_result["score"] is None:
            rank = len(candidates) + 1
            reciprocal_rank = 0.0
            scored = False

        else:
            # Average rank for tied scores.
            score = held_result["score"]

            better = sum(
                item["score"] is not None
                and item["score"] > score + 1e-10
                for item in ranked
            )

            tied = sum(
                item["score"] is not None
                and abs(
                    item["score"] - score
                ) <= 1e-10
                for item in ranked
            )

            rank = (
                better + (tied + 1) / 2
            )

            reciprocal_rank = 1.0 / rank
            scored = True

        folds.append({
            "held_out_index": held_out,
            "rank": rank,
            "reciprocal_rank": reciprocal_rank,
            "score": held_result["score"],
            "scored": scored,
            "candidate_count": len(candidates),
            "scored_candidates": scored_candidates
        })

    ranks = np.array([
        fold["rank"]
        for fold in folds
    ], dtype=float)

    result = {
        "folds": len(folds),

        "mrr": float(np.mean([
            fold["reciprocal_rank"]
            for fold in folds
        ])),

        "mean_rank": float(ranks.mean()),

        "median_rank": float(
            np.median(ranks)
        ),

        "hit_at_5": float(
            np.mean(ranks <= 5)
        ),

        "hit_at_10": float(
            np.mean(ranks <= 10)
        ),

        "hit_at_20": float(
            np.mean(ranks <= 20)
        ),

        "hit_at_30": float(
            np.mean(ranks <= 30)
        ),

        "coverage": float(np.mean([
            fold["scored"]
            for fold in folds
        ])),

        "mean_scored_candidates": float(
            np.mean([
                fold["scored_candidates"]
                for fold in folds
            ])
        )
    }

    return result, folds


def evaluate_all_neighbors(
    combined,
    reference_indices,
    unselected_indices
):
    # Compute sorted similarities once per fold,
    # then reuse them for every neighbor count.

    all_folds = {
        k: []
        for k in NEIGHBOR_COUNTS
    }

    for held_out in reference_indices:
        training = [
            i for i in reference_indices
            if i != held_out
        ]

        candidates = sorted(
            unselected_indices + [held_out]
        )

        held_position = candidates.index(
            held_out
        )

        values = combined[
            np.ix_(candidates, training)
        ]

        valid_counts = np.sum(
            np.isfinite(values),
            axis=1
        )

        ordered = np.sort(
            np.where(
                np.isfinite(values),
                values,
                -np.inf
            ),
            axis=1
        )[:, ::-1]

        ordered = np.where(
            np.isfinite(ordered),
            ordered,
            0.0
        )

        cumulative = np.cumsum(
            ordered,
            axis=1
        )

        for k in NEIGHBOR_COUNTS:
            actual_k = min(
                k,
                len(training)
            )

            counts = np.minimum(
                valid_counts,
                actual_k
            )

            scores = np.full(
                len(candidates),
                np.nan
            )

            np.divide(
                cumulative[:, actual_k - 1],
                counts,
                out=scores,
                where=counts > 0
            )

            held_score = scores[
                held_position
            ]

            scored_candidates = int(
                np.isfinite(scores).sum()
            )

            if not np.isfinite(held_score):
                rank = len(candidates) + 1
                rr = 0.0
                scored = False
                held_score = None

            else:
                better = np.sum(
                    scores > held_score + 1e-10
                )

                tied = np.sum(
                    np.abs(
                        scores - held_score
                    ) <= 1e-10
                )

                rank = float(
                    better + (tied + 1) / 2
                )

                rr = 1.0 / rank
                scored = True
                held_score = float(held_score)

            all_folds[k].append({
                "held_out_index": held_out,
                "rank": rank,
                "reciprocal_rank": rr,
                "score": held_score,
                "scored": scored,
                "candidate_count": len(candidates),
                "scored_candidates": scored_candidates
            })

    results = {}

    for k, folds in all_folds.items():
        ranks = np.array([
            fold["rank"]
            for fold in folds
        ], dtype=float)

        results[k] = ({
            "folds": len(folds),

            "mrr": float(np.mean([
                fold["reciprocal_rank"]
                for fold in folds
            ])),

            "mean_rank": float(ranks.mean()),

            "median_rank": float(
                np.median(ranks)
            ),

            "hit_at_5": float(
                np.mean(ranks <= 5)
            ),

            "hit_at_10": float(
                np.mean(ranks <= 10)
            ),

            "hit_at_20": float(
                np.mean(ranks <= 20)
            ),

            "hit_at_30": float(
                np.mean(ranks <= 30)
            ),

            "coverage": float(np.mean([
                fold["scored"]
                for fold in folds
            ])),

            "mean_scored_candidates": float(
                np.mean([
                    fold["scored_candidates"]
                    for fold in folds
                ])
            )
        }, folds)

    return results


def sort_key(result):
    return (
        -result["mrr"],
        -result["hit_at_10"],
        result["mean_rank"],
        result["configuration_id"]
    )


def print_results(results, limit=20):
    print(
        f"{'Rank':>4} "
        f"{'Configuration':<31} "
        f"{'Norm':<13} "
        f"{'Missing':<10} "
        f"{'K':>3} "
        f"{'Tempo':>5} "
        f"{'MRR':>7} "
        f"{'Mean':>7} "
        f"{'H@10':>7} "
        f"{'H@20':>7}"
    )

    print("-" * 115)

    for position, result in enumerate(
        results[:limit],
        1
    ):
        print(
            f"{position:4d} "
            f"{result['weight_name']:<31} "
            f"{result['normalization']:<13} "
            f"{result['missing_policy']:<10} "
            f"{result['neighbors']:3d} "
            f"{str(result['use_tempo']):>5} "
            f"{result['mrr']:7.4f} "
            f"{result['mean_rank']:7.2f} "
            f"{result['hit_at_10']:7.3f} "
            f"{result['hit_at_20']:7.3f}"
        )


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--playlist",
        default="Gentle Flow"
    )

    parser.add_argument(
        "--top",
        type=int,
        default=30
    )

    args = parser.parse_args()

    started = time.perf_counter()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    data = v2.load_data(conn)

    rows = data["rows"]

    playlist_id, reference_ids = (
        v1.load_reference(
            conn,
            args.playlist
        )
    )

    references = [
        i for i, row in enumerate(rows)
        if row["song_id"] in reference_ids
    ]

    unselected = [
        i for i, row in enumerate(rows)
        if row["song_id"] not in reference_ids
    ]

    if len(references) != len(reference_ids):
        raise RuntimeError(
            "Missing reference songs"
        )

    if len(references) < 2:
        raise RuntimeError(
            "At least two references required"
        )

    print("=" * 76)
    print("SYNCIF — RECOMMENDATION VALIDATOR V2")
    print("=" * 76)

    print("Playlist:", args.playlist)
    print("Songs:", len(rows))
    print("References:", len(references))
    print("Unselected:", len(unselected))
    print("Weight configurations:",
          len(WEIGHT_CONFIGURATIONS))

    matrices, fingerprint = (
        v2.build_matrices(data)
    )

    jobs = []

    for name, weight in (
        WEIGHT_CONFIGURATIONS.items()
    ):
        active = [
            key for key, value in weight.items()
            if value > 0
        ]

        tempo_options = (
            (True, False)
            if weight["acoustic"] > 0
            else (False,)
        )

        missing_options = (
            MISSING_POLICIES
            if (
                weight["style"] > 0
                or weight["content"] > 0
            )
            else ("available",)
        )

        for normalization in NORMALIZATIONS:
            for missing in missing_options:
                for tempo in tempo_options:
                    jobs.append((
                        name,
                        weight,
                        normalization,
                        missing,
                        tempo
                    ))

    print("Matrix configurations:", len(jobs))

    print(
        "Ranking configurations:",
        len(jobs) * len(NEIGHBOR_COUNTS)
    )

    print(
        "Total validation folds:",
        len(jobs)
        * len(NEIGHBOR_COUNTS)
        * len(references)
    )

    prepared_cache = {}

    for normalization in NORMALIZATIONS:
        for missing in MISSING_POLICIES:
            prepared_cache[
                normalization,
                missing
            ] = prepare_matrices(
                matrices,
                normalization,
                missing
            )

    results = []
    fold_results = []

    # Verify optimized evaluation against
    # the actual ranking function.

    baseline = v2.combine_matrices(
        matrices,
        v2.DEFAULT_WEIGHTS,
        use_tempo=True
    )

    slow_result, slow_folds = evaluate(
        baseline,
        references,
        unselected,
        neighbors=3
    )

    fast_result, fast_folds = (
        evaluate_all_neighbors(
            baseline,
            references,
            unselected
        )[3]
    )

    if not np.allclose(
        [fold["rank"] for fold in slow_folds],
        [fold["rank"] for fold in fast_folds]
    ):
        raise RuntimeError(
            "Optimized ranking verification failed"
        )

    print(
        "Optimized ranking verification: PASSED"
    )

    for (
        name,
        weight,
        normalization,
        missing,
        tempo
    ) in tqdm(
        jobs,
        desc="Validating",
        unit="config"
    ):
        prepared = prepared_cache[
            normalization,
            missing
        ]

        combined = v2.combine_matrices(
            prepared,
            weight,
            use_tempo=tempo
        )

        evaluated = evaluate_all_neighbors(
            combined,
            references,
            unselected
        )

        for k, (
            metrics,
            folds
        ) in evaluated.items():

            configuration_id = (
                f"{name}"
                f"__{normalization}"
                f"__{missing}"
                f"__k{k}"
                f"__tempo{int(tempo)}"
            )

            result = {
                "configuration_id": configuration_id,
                "weight_name": name,
                "weights": weight,
                "normalization": normalization,
                "missing_policy": missing,
                "neighbors": k,
                "use_tempo": tempo,
                **metrics
            }

            results.append(result)

            for fold in folds:
                row = rows[
                    fold["held_out_index"]
                ]

                fold_results.append({
                    "configuration_id": configuration_id,
                    "song_id": row["song_id"],
                    "title": row["title"],
                    **fold
                })

    results.sort(key=sort_key)

    for rank, result in enumerate(
        results,
        1
    ):
        result["configuration_rank"] = rank

    best_by_weight = {}

    for result in results:
        name = result["weight_name"]

        if name not in best_by_weight:
            best_by_weight[name] = result

    independent = sorted(
        [
            result
            for name, result
            in best_by_weight.items()
            if name.startswith("A")
        ],
        key=sort_key
    )

    audio_only = [
        result for result in results
        if result["weights"]["style"] == 0
        and result["weights"]["content"] == 0
    ]

    full_coverage = [
        result for result in results
        if result["coverage"] == 1.0
        and abs(
            result["mean_scored_candidates"]
            - (len(unselected) + 1)
        ) < 1e-9
    ]

    v1_baseline = next(
        result for result in results
        if result["weight_name"] == "F01_V1_Default"
        and result["normalization"] == "raw"
        and result["missing_policy"] == "available"
        and result["neighbors"] == 5
        and result["use_tempo"]
    )

    v2_baseline = next(
        result for result in results
        if result["weight_name"] == "E01_V2_Default"
        and result["normalization"] == "raw"
        and result["missing_policy"] == "available"
        and result["neighbors"] == 3
        and result["use_tempo"]
    )

    elapsed = (
        time.perf_counter() - started
    )

    summary = {
        "validator_version": VALIDATOR_VERSION,
        "playlist_id": playlist_id,
        "playlist_name": args.playlist,
        "data_fingerprint": fingerprint,
        "songs": len(rows),
        "references": len(references),
        "unselected": len(unselected),
        "weight_configurations": len(
            WEIGHT_CONFIGURATIONS
        ),
        "ranking_configurations": len(results),
        "validation_folds": len(fold_results),
        "elapsed_seconds": elapsed,
        "best_overall": results[0],
        "best_audio_only": audio_only[0],
        "best_full_coverage": full_coverage[0],
        "v1_baseline": v1_baseline,
        "v2_baseline": v2_baseline,
        "independent_components": independent,
        "best_by_weight": best_by_weight
    }

    log_dir = ROOT / "logs"

    log_dir.mkdir(
        parents=True,
        exist_ok=True
    )

    json_path = (
        log_dir
        / "recommendation_validation_v2.json"
    )

    csv_path = (
        log_dir
        / "recommendation_validation_v2.csv"
    )

    folds_path = (
        log_dir
        / "recommendation_validation_v2_folds.csv"
    )

    json_path.write_text(
        json.dumps(
            {
                "summary": summary,
                "results": results
            },
            ensure_ascii=False,
            indent=2,
            allow_nan=False
        ),
        encoding="utf-8"
    )

    with csv_path.open(
        "w",
        encoding="utf-8-sig",
        newline=""
    ) as file:

        fields = list(results[0].keys())

        writer = csv.DictWriter(
            file,
            fieldnames=fields
        )

        writer.writeheader()

        for result in results:
            row = result.copy()

            row["weights"] = json.dumps(
                row["weights"],
                sort_keys=True
            )

            writer.writerow(row)

    with folds_path.open(
        "w",
        encoding="utf-8-sig",
        newline=""
    ) as file:

        writer = csv.DictWriter(
            file,
            fieldnames=list(
                fold_results[0].keys()
            )
        )

        writer.writeheader()
        writer.writerows(fold_results)

    print()
    print("=" * 115)
    print("TOP CONFIGURATIONS")
    print("=" * 115)

    print_results(
        results,
        limit=args.top
    )

    print()
    print("=" * 115)
    print("INDEPENDENT COMPONENT PERFORMANCE")
    print("=" * 115)

    print_results(
        independent,
        limit=6
    )

    print()
    print("=" * 115)
    print("BASELINE COMPARISON")
    print("=" * 115)

    print_results([
        v1_baseline,
        v2_baseline,
        audio_only[0],
        full_coverage[0],
        results[0]
    ], limit=5)

    print()
    print("=" * 76)
    print("BEST OVERALL CONFIGURATION")
    print("=" * 76)

    print(json.dumps(
        results[0],
        indent=2
    ))

    print()
    print("=" * 76)
    print("BEST AUDIO-ONLY CONFIGURATION")
    print("=" * 76)

    print(json.dumps(
        audio_only[0],
        indent=2
    ))

    print()
    print("=" * 76)
    print("VALIDATION COMPLETE")
    print("=" * 76)

    print("Configurations:", len(results))
    print("Validation folds:", len(fold_results))
    print(f"Elapsed: {elapsed:.2f}s")
    print("JSON:", json_path)
    print("CSV:", csv_path)
    print("Folds:", folds_path)

    conn.close()


if __name__ == "__main__":
    main()
