import math
import random

import numpy as np

from scipy.optimize import (
    milp,
    Bounds,
    LinearConstraint
)

VERSION = "1.0.0"

DEFAULT_DURATION_TOLERANCE = 0.02

DEFAULT_MINIMUM_SCORES = {
    "sound": 0.78,
    "balanced": 0.55,
    "theme": 0.40,
    "best": 0.55
}


def duration(tracks, crossfade):

    if not tracks:
        return 0.0

    return (
        sum(
            row["duration_seconds"]
            for row in tracks
        )
        - crossfade * (len(tracks) - 1)
    )


def reference_target(count, ratio):

    return int(
        math.floor(count * ratio + 0.5)
    )


def optimize(
    candidates,
    target,
    crossfade,
    mode,
    reference_ratio,
    seed,
    variation,
    tolerance=DEFAULT_DURATION_TOLERANCE,
    minimum_score=0.0
):

    if mode not in (
        "reference",
        "automatic",
        "hybrid"
    ):
        raise ValueError(
            f"Unsupported optimization mode: {mode}"
        )

    if not 0 <= tolerance < 1:
        raise ValueError(
            "Invalid duration tolerance."
        )

    if not 0 <= minimum_score <= 1:
        raise ValueError(
            "Invalid minimum score."
        )

    if target <= 0:
        raise ValueError(
            "Target duration must be positive."
        )

    pool = []
    seen = set()

    exclusions = {
        "minimum_score": 0,
        "crossfade": 0,
        "selection_mode": 0,
        "duplicate": 0,
        "rejected": 0,
        "invalid": 0
    }

    for row in sorted(
        candidates,
        key=lambda item: item["song_id"]
    ):

        song_id = row["song_id"]

        if song_id in seen:
            exclusions["duplicate"] += 1
            continue

        seen.add(song_id)

        if row.get("feedback_status") == "rejected":
            exclusions["rejected"] += 1
            continue

        score = row.get("similarity_score")
        utility = row.get("selection_score")
        seconds = row.get("duration_seconds")

        if (
            score is None
            or utility is None
            or seconds is None
            or not math.isfinite(score)
            or not math.isfinite(utility)
            or not math.isfinite(seconds)
        ):
            exclusions["invalid"] += 1
            continue

        if score < minimum_score:
            exclusions["minimum_score"] += 1
            continue

        if seconds <= 2 * crossfade:
            exclusions["crossfade"] += 1
            continue

        if (
            mode == "reference"
            and not row["is_reference"]
        ):
            exclusions["selection_mode"] += 1
            continue

        if (
            mode == "automatic"
            and row["is_reference"]
        ):
            exclusions["selection_mode"] += 1
            continue

        pool.append(row)

    if not pool:
        raise ValueError(
            "No eligible songs after optimization filters."
        )

    rng = random.Random(seed)

    n = len(pool)

    durations = np.array([
        row["duration_seconds"] - crossfade
        for row in pool
    ], dtype=float)

    scores = np.array([
        row["selection_score"]
        for row in pool
    ], dtype=float)

    variations = np.array([
        rng.uniform(-variation, variation)
        for _ in pool
    ], dtype=float)

    utilities = scores + variations

    references = np.array([
        int(row["is_reference"])
        for row in pool
    ], dtype=float)

    lower = target * (1 - tolerance)
    upper = target * (1 + tolerance)

    lower_adjusted = lower - crossfade
    upper_adjusted = upper - crossfade

    sorted_durations = np.sort(durations)

    shortest = np.concatenate((
        [0.0],
        np.cumsum(sorted_durations)
    ))

    longest = np.concatenate((
        [0.0],
        np.cumsum(sorted_durations[::-1])
    ))

    feasible_counts = []

    available_references = int(
        references.sum()
    )

    available_new = n - available_references

    for count in range(1, n + 1):

        if shortest[count] > upper_adjusted:
            continue

        if longest[count] < lower_adjusted:
            continue

        if mode == "hybrid":

            required_references = reference_target(
                count,
                reference_ratio
            )

            required_new = (
                count - required_references
            )

            if (
                required_references
                > available_references
                or required_new
                > available_new
            ):
                continue

        feasible_counts.append(count)

    if not feasible_counts:
        raise ValueError(
            "No feasible track count for the requested "
            "duration, reference ratio and minimum score."
        )

    print()
    print("=" * 76)
    print("PLAYLIST OPTIMIZATION")
    print("=" * 76)

    print("Eligible songs:", n)
    print("Reference songs:", available_references)
    print("New songs:", available_new)
    print("Minimum score:", minimum_score)
    print("Duration tolerance:", f"{tolerance:.1%}")
    print(
        "Duration range:",
        f"{lower:.2f} - {upper:.2f} seconds"
    )
    print("Feasible track counts:", feasible_counts)

    best = None
    solved_counts = 0
    infeasible_counts = 0
    unresolved_counts = []

    for count in feasible_counts:

        matrix = [
            durations,
            np.ones(n)
        ]

        lb = [
            lower_adjusted,
            count
        ]

        ub = [
            upper_adjusted,
            count
        ]

        if mode == "hybrid":

            required_references = reference_target(
                count,
                reference_ratio
            )

            matrix.append(references)
            lb.append(required_references)
            ub.append(required_references)

        constraints = LinearConstraint(
            np.vstack(matrix),
            np.array(lb),
            np.array(ub)
        )

        result = milp(
            c=-utilities,
            integrality=np.ones(n),
            bounds=Bounds(
                np.zeros(n),
                np.ones(n)
            ),
            constraints=constraints,
            options={
                "time_limit": 10.0,
                "mip_rel_gap": 0.0001
            }
        )

        if result.status == 2:
            infeasible_counts += 1
            continue

        if result.status != 0:
            unresolved_counts.append(count)

        if result.x is None:
            continue

        indices = np.flatnonzero(
            result.x > 0.5
        )

        if len(indices) != count:
            continue

        selected = [
            pool[i]
            for i in indices
        ]

        actual_duration = duration(
            selected,
            crossfade
        )

        if not (
            lower - 0.001
            <= actual_duration
            <= upper + 0.001
        ):
            continue

        actual_references = sum(
            row["is_reference"]
            for row in selected
        )

        if mode == "hybrid":

            if actual_references != reference_target(
                count,
                reference_ratio
            ):
                continue

        solved_counts += 1

        mean_utility = float(
            np.mean(utilities[indices])
        )

        mean_similarity = float(np.mean([
            row["similarity_score"]
            for row in selected
        ]))

        difference = abs(
            actual_duration - target
        )

        key = (
            mean_utility,
            -difference
        )

        if best is None or key > best["key"]:

            best = {
                "key": key,
                "selected": selected,
                "mean_utility": mean_utility,
                "mean_similarity": mean_similarity,
                "duration": actual_duration,
                "count": count,
                "reference_count": actual_references
            }

    if best is None:

        if unresolved_counts:
            raise ValueError(
                "Optimization ended without a feasible "
                "solution; some solver runs were unresolved."
            )

        raise ValueError(
            "No playlist satisfies all constraints."
        )

    selected = sorted(
        best["selected"],
        key=lambda row: (
            -row["selection_score"],
            row["song_id"]
        )
    )

    report = {
        "optimizer_version": VERSION,
        "method": "mixed_integer_linear_programming",
        "minimum_score": minimum_score,
        "duration_tolerance": tolerance,
        "eligible_candidates": n,
        "feasible_track_counts": feasible_counts,
        "solved_track_counts": solved_counts,
        "infeasible_track_counts": infeasible_counts,
        "unresolved_track_counts": unresolved_counts,
        "solver_status": (
            "feasible_not_proven_optimal"
            if unresolved_counts
            else "solved_within_mip_tolerance"
        ),
        "mean_similarity": best["mean_similarity"],
        "mean_utility": best["mean_utility"],
        "selected_track_count": best["count"],
        "selected_reference_count": best["reference_count"],
        "estimated_duration_seconds": best["duration"],
        "exclusions": exclusions
    }

    print()
    print("Solved track counts:", solved_counts)
    print("Infeasible track counts:", infeasible_counts)
    print("Unresolved track counts:", unresolved_counts)
    print("Selected tracks:", best["count"])
    print(
        "Mean similarity:",
        f"{best['mean_similarity'] * 100:.2f}"
    )
    print(
        "Duration difference:",
        f"{best['duration'] - target:+.2f}s"
    )
    print("Solver status:", report["solver_status"])

    return selected, report
