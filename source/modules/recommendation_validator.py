import argparse
import csv
import json
import sqlite3
from pathlib import Path

import numpy as np

import similarity_engine as engine


VALIDATOR_VERSION = "1.0.0"

ROOT = engine.ROOT
DB_PATH = engine.DB_PATH

WEIGHT_CONFIGS = {
    "A_audio_only":       (1.00, 0.00, 0.00),
    "B_style_only":       (0.00, 1.00, 0.00),
    "C_content_only":     (0.00, 0.00, 1.00),
    "D_audio_90":         (0.90, 0.10, 0.00),
    "E_audio_80":         (0.80, 0.20, 0.00),
    "F_audio_70":         (0.70, 0.30, 0.00),
    "G_audio_50":         (0.50, 0.50, 0.00),
    "H_combined_80":      (0.80, 0.15, 0.05),
    "I_combined_70":      (0.70, 0.20, 0.10),
    "J_current":         (0.60, 0.30, 0.10)
}

NEIGHBOR_CONFIGS = [1, 3, 5, 10, 20]

HIT_THRESHOLDS = [5, 10, 20, 30]


def build_similarity_matrices(rows, reference_indices):

    n = len(rows)
    r = len(reference_indices)

    print("Building audio feature matrices...")

    audio_features = engine.build_audio_matrices(rows)

    tempos = [
        engine.effective_tempo(
            row["tempo_bpm"],
            row["prompt_bpm"]
        )
        for row in rows
    ]

    print("Building style feature matrix...")

    style_features = engine.build_text_matrix([
        engine.positive_style(row)
        for row in rows
    ])

    print("Building content feature matrix...")

    content_features = engine.build_text_matrix([
        engine.combine_text(
            row,
            engine.CONTENT_FIELDS
        )
        for row in rows
    ])

    audio_with_tempo = np.full((n, r), np.nan)
    audio_without_tempo = np.full((n, r), np.nan)

    style = np.full((n, r), np.nan)
    content = np.full((n, r), np.nan)

    print("Calculating pairwise similarities...")

    for col, j in enumerate(reference_indices):

        for i in range(n):

            if i == j:
                continue

            audio_score, groups = engine.audio_similarity(
                audio_features,
                tempos,
                i,
                j
            )

            audio_with_tempo[i, col] = audio_score

            # Recalculate the rhythm group without tempo.

            rhythm_matrix = audio_features["rhythm"]

            rhythm_distance = float(np.sqrt(
                np.mean(
                    (rhythm_matrix[i] - rhythm_matrix[j]) ** 2
                )
            ))

            groups["rhythm"] = float(
                np.exp(-rhythm_distance)
            )

            audio_without_tempo[i, col] = sum(
                groups[group]
                * engine.AUDIO_GROUPS[group]["weight"]
                for group in groups
            )

            style_score = engine.text_similarity(
                style_features,
                i,
                j
            )

            content_score = engine.text_similarity(
                content_features,
                i,
                j
            )

            if style_score is not None:
                style[i, col] = style_score

            if content_score is not None:
                content[i, col] = content_score

        if (col + 1) % 10 == 0 or col + 1 == r:
            print(
                f"  Reference comparisons: "
                f"{col + 1}/{r}"
            )

    return {
        "audio_with_tempo": audio_with_tempo,
        "audio_without_tempo": audio_without_tempo,
        "style": style,
        "content": content
    }


def combine_matrices(audio, style, content, weights):

    numerator = np.zeros_like(audio)
    denominator = np.zeros_like(audio)

    for matrix, weight in zip(
        (audio, style, content),
        weights
    ):

        if weight == 0:
            continue

        available = np.isfinite(matrix)

        numerator += np.where(
            available,
            matrix,
            0.0
        ) * weight

        denominator += available * weight

    result = np.full_like(audio, np.nan)

    np.divide(
        numerator,
        denominator,
        out=result,
        where=denominator > 0
    )

    return result


def nearest_neighbor_scores(matrix, neighbors):

    valid = np.isfinite(matrix)

    sortable = np.where(
        valid,
        matrix,
        -np.inf
    )

    sorted_scores = np.sort(
        sortable,
        axis=1
    )[:, ::-1]

    top_scores = sorted_scores[:, :neighbors]

    available = np.isfinite(top_scores)

    counts = available.sum(axis=1)

    totals = np.where(
        available,
        top_scores,
        0.0
    ).sum(axis=1)

    scores = np.full(
        matrix.shape[0],
        np.nan
    )

    np.divide(
        totals,
        counts,
        out=scores,
        where=counts > 0
    )

    return scores


def validate_configuration(
    rows,
    combined,
    reference_indices,
    non_reference_indices,
    neighbors
):

    details = []

    for held_col, held_index in enumerate(
        reference_indices
    ):

        # Exclude the held-out reference from training.

        training_columns = [
            col
            for col in range(len(reference_indices))
            if col != held_col
        ]

        # Candidates: all non-reference songs plus
        # the single held-out reference song.

        candidates = (
            non_reference_indices
            + [held_index]
        )

        candidate_matrix = combined[
            np.ix_(
                candidates,
                training_columns
            )
        ]

        scores = nearest_neighbor_scores(
            candidate_matrix,
            neighbors
        )

        target_score = scores[-1]

        if not np.isfinite(target_score):

            details.append({
                "song_id": rows[held_index]["song_id"],
                "title": rows[held_index]["title"],
                "rank": None,
                "score": None,
                "candidate_count": len(candidates),
                "scored_candidates": int(
                    np.isfinite(scores).sum()
                )
            })

            continue

        valid_scores = scores[np.isfinite(scores)]

        # Average rank for tied scores.

        tied = np.isclose(
            valid_scores,
            target_score,
            rtol=0.0,
            atol=1e-12
        )

        better = int(np.sum(
            (valid_scores > target_score) & ~tied
        ))

        equal = int(np.sum(tied))

        rank = 1 + better + (equal - 1) / 2

        details.append({
            "song_id": rows[held_index]["song_id"],
            "title": rows[held_index]["title"],
            "rank": float(rank),
            "score": float(target_score),
            "candidate_count": len(candidates),
            "scored_candidates": len(valid_scores)
        })

    return details


def calculate_metrics(details):

    # Unscorable held-out songs receive the worst rank.
    # Their reciprocal rank and hit indicators are zero.

    ranks = np.array([
        item["rank"]
        if item["rank"] is not None
        else item["candidate_count"] + 1
        for item in details
    ], dtype=float)

    scored = np.array([
        item["rank"] is not None
        for item in details
    ])

    metrics = {
        "folds": len(details),
        "scored_folds": int(scored.sum()),
        "coverage": float(scored.mean()),
        "mean_rank": float(ranks.mean()),
        "median_rank": float(np.median(ranks)),
        "mrr": float(np.mean(
            np.where(scored, 1.0 / ranks, 0.0)
        )),
        "mean_scored_candidates": float(np.mean([
            item["scored_candidates"]
            for item in details
        ]))
    }

    for k in HIT_THRESHOLDS:

        metrics[f"hit_rate_at_{k}"] = float(
            np.mean(scored & (ranks <= k))
        )

    return metrics


def print_results(results):

    print()
    print("=" * 105)
    print("VALIDATION RESULTS — TOP 20 CONFIGURATIONS")
    print("=" * 105)

    print(
        f"{'Rank':>4} "
        f"{'Model':<20} "
        f"{'K':>3} "
        f"{'Tempo':>6} "
        f"{'MeanRank':>9} "
        f"{'Median':>8} "
        f"{'MRR':>7} "
        f"{'Hit@5':>7} "
        f"{'Hit@10':>7} "
        f"{'Hit@20':>7} "
        f"{'Coverage':>8}"
    )

    print("-" * 105)

    for rank, result in enumerate(
        results[:20],
        1
    ):

        print(
            f"{rank:4d} "
            f"{result['model']:<20} "
            f"{result['neighbors']:3d} "
            f"{str(result['use_tempo']):>6} "
            f"{result['mean_rank']:9.2f} "
            f"{result['median_rank']:8.2f} "
            f"{result['mrr']:7.4f} "
            f"{result['hit_rate_at_5']:7.1%} "
            f"{result['hit_rate_at_10']:7.1%} "
            f"{result['hit_rate_at_20']:7.1%} "
            f"{result['coverage']:8.1%}"
        )


def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--playlist",
        default=engine.DEFAULT_PLAYLIST
    )

    args = parser.parse_args()

    print("=" * 72)
    print("SYNCIF MUSIC STUDIO — RECOMMENDATION VALIDATOR")
    print("=" * 72)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    try:

        rows = engine.load_songs(conn)

        playlist_id, reference_ids = engine.load_reference(
            conn,
            args.playlist
        )

    finally:

        conn.close()

    reference_indices = [
        i for i, row in enumerate(rows)
        if row["song_id"] in reference_ids
    ]

    non_reference_indices = [
        i for i, row in enumerate(rows)
        if row["song_id"] not in reference_ids
    ]

    if len(reference_indices) < 2:
        raise RuntimeError(
            "At least two reference songs are required"
        )

    if len(reference_indices) != len(reference_ids):
        raise RuntimeError(
            "Some reference songs lack audio analysis"
        )

    neighbor_configs = [
        k for k in NEIGHBOR_CONFIGS
        if k < len(reference_indices)
    ]

    configuration_count = (
        len(WEIGHT_CONFIGS)
        * len(neighbor_configs)
        * 2
    )

    print("Validator version: ", VALIDATOR_VERSION)
    print("Engine version:    ", engine.ENGINE_VERSION)
    print("Reference playlist:", args.playlist)
    print("Analyzed songs:    ", len(rows))
    print("Reference songs:   ", len(reference_indices))
    print("Non-reference:     ", len(non_reference_indices))
    print("Configurations:    ", configuration_count)
    print(
        "Validation folds:  ",
        configuration_count * len(reference_indices)
    )
    print()

    matrices = build_similarity_matrices(
        rows,
        reference_indices
    )

    results = []
    fold_results = []

    completed = 0

    print()
    print("Evaluating configurations...")

    for model, weights in WEIGHT_CONFIGS.items():

        for use_tempo in (True, False):

            audio = matrices[
                "audio_with_tempo"
                if use_tempo
                else "audio_without_tempo"
            ]

            combined = combine_matrices(
                audio,
                matrices["style"],
                matrices["content"],
                weights
            )

            for neighbors in neighbor_configs:

                details = validate_configuration(
                    rows,
                    combined,
                    reference_indices,
                    non_reference_indices,
                    neighbors
                )

                metrics = calculate_metrics(details)

                result = {
                    "model": model,
                    "audio_weight": weights[0],
                    "style_weight": weights[1],
                    "content_weight": weights[2],
                    "neighbors": neighbors,
                    "use_tempo": use_tempo,
                    **metrics
                }

                results.append(result)

                for detail in details:

                    fold_results.append({
                        "model": model,
                        "neighbors": neighbors,
                        "use_tempo": use_tempo,
                        **detail
                    })

                completed += 1

                if completed % 10 == 0:

                    print(
                        f"  Completed: "
                        f"{completed}/{configuration_count}"
                    )

    # Primary ranking criterion: MRR.
    # Mean rank is used as a secondary criterion.

    results.sort(
        key=lambda result: (
            -result["mrr"],
            result["mean_rank"]
        )
    )

    for rank, result in enumerate(results, 1):
        result["configuration_rank"] = rank

    baseline = next(
        result for result in results
        if result["model"] == "J_current"
        and result["neighbors"] == 5
        and result["use_tempo"]
    )

    best = results[0]

    summary = {
        "validator_version": VALIDATOR_VERSION,
        "engine_version": engine.ENGINE_VERSION,
        "validated_at": engine.now(),
        "playlist_id": playlist_id,
        "playlist_name": args.playlist,
        "analyzed_songs": len(rows),
        "reference_songs": len(reference_indices),
        "non_reference_songs": len(non_reference_indices),
        "configurations": len(results),
        "total_folds": len(fold_results),
        "ranking_metric": "mrr",
        "baseline": baseline,
        "best_configuration": best
    }

    log_dir = ROOT / "logs"
    log_dir.mkdir(exist_ok=True)

    json_path = log_dir / "recommendation_validation.json"

    csv_path = log_dir / "recommendation_validation.csv"

    folds_path = log_dir / "recommendation_validation_folds.csv"

    json_path.write_text(
        json.dumps(
            {
                "summary": summary,
                "results": results
            },
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    with csv_path.open(
        "w",
        encoding="utf-8-sig",
        newline=""
    ) as f:

        writer = csv.DictWriter(
            f,
            fieldnames=list(results[0].keys())
        )

        writer.writeheader()
        writer.writerows(results)

    with folds_path.open(
        "w",
        encoding="utf-8-sig",
        newline=""
    ) as f:

        writer = csv.DictWriter(
            f,
            fieldnames=list(fold_results[0].keys())
        )

        writer.writeheader()
        writer.writerows(fold_results)

    print_results(results)

    print()
    print("=" * 72)
    print("CURRENT BASELINE")
    print("=" * 72)

    print(json.dumps(
        baseline,
        indent=2
    ))

    print()
    print("=" * 72)
    print("BEST CONFIGURATION")
    print("=" * 72)

    print(json.dumps(
        best,
        indent=2
    ))

    print()
    print("=" * 72)
    print("VALIDATION COMPLETE")
    print("=" * 72)

    print("Configurations:", len(results))
    print("Total folds:   ", len(fold_results))
    print("JSON:          ", json_path)
    print("CSV:           ", csv_path)
    print("Fold details:  ", folds_path)


if __name__ == "__main__":
    main()
