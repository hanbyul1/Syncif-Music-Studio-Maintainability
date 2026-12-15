import math

import librosa
import numpy as np
import soundfile as sf


VERSION = "1.0.0"

ANALYSIS_SR = 22050
BOUNDARY_SECONDS = 20.0

MAX_SILENCE_TRIM = 3.0
SILENCE_THRESHOLD_DB = -55.0
SILENCE_WINDOW_SECONDS = 0.05
SILENCE_PADDING_SECONDS = 0.10

CROSSFADE_CANDIDATES = (
    1, 2, 3, 4, 6, 8, 10, 12
)

WEIGHTS = {
    "energy_gap": 0.35,
    "energy_jump": 0.20,
    "harmonic_conflict": 0.20,
    "rhythmic_conflict": 0.15,
    "overlap_penalty": 0.10
}

EPS = 1e-10


def rms(audio):

    audio = np.asarray(audio, dtype=np.float64)

    if audio.size == 0:
        return 0.0

    return float(
        np.sqrt(np.mean(audio ** 2))
    )


def db(value):

    return float(
        20 * np.log10(max(value, EPS))
    )


def frame_rms(audio, sample_rate, seconds=0.05):

    size = max(
        1,
        round(seconds * sample_rate)
    )

    count = len(audio) // size

    if count == 0:
        return np.array([rms(audio)])

    frames = audio[:count * size].reshape(
        count, size, -1
    )

    return np.sqrt(
        np.mean(
            frames.astype(np.float64) ** 2,
            axis=(1, 2)
        )
    )


def detect_silence(audio, sample_rate, reverse=False):

    if reverse:
        audio = audio[::-1]

    levels = frame_rms(
        audio,
        sample_rate,
        SILENCE_WINDOW_SECONDS
    )

    threshold = 10 ** (
        SILENCE_THRESHOLD_DB / 20
    )

    active = np.flatnonzero(
        levels >= threshold
    )

    if len(active) == 0:
        return 0.0

    seconds = (
        active[0] * SILENCE_WINDOW_SECONDS
        - SILENCE_PADDING_SECONDS
    )

    return float(
        np.clip(
            seconds,
            0,
            MAX_SILENCE_TRIM
        )
    )


def to_mono(audio, sample_rate):

    if audio.ndim == 2:

        audio = np.mean(
            audio,
            axis=1
        )

    audio = np.asarray(
        audio,
        dtype=np.float32
    )

    if sample_rate != ANALYSIS_SR:

        audio = librosa.resample(
            audio,
            orig_sr=sample_rate,
            target_sr=ANALYSIS_SR
        )

    return audio


def analyze_boundary(audio, sample_rate):

    mono = to_mono(
        audio,
        sample_rate
    )

    harmonic, percussive = librosa.effects.hpss(
        mono
    )

    harmonic_energy = float(
        np.sum(harmonic ** 2)
    )

    percussive_energy = float(
        np.sum(percussive ** 2)
    )

    percussion_ratio = (
        percussive_energy
        / (
            harmonic_energy
            + percussive_energy
            + EPS
        )
    )

    chroma = librosa.feature.chroma_stft(
        y=harmonic,
        sr=ANALYSIS_SR
    )

    chroma_vector = np.mean(
        chroma,
        axis=1
    )

    norm = np.linalg.norm(
        chroma_vector
    )

    if norm > EPS:
        chroma_vector /= norm

    onset = librosa.onset.onset_strength(
        y=mono,
        sr=ANALYSIS_SR
    )

    onset_mean = float(
        np.mean(onset)
    )

    levels = frame_rms(
        audio,
        sample_rate,
        seconds=0.25
    )

    count = max(
        1,
        len(levels) // 4
    )

    early = float(
        np.mean(levels[:count])
    )

    late = float(
        np.mean(levels[-count:])
    )

    return {
        "rms": rms(audio),
        "rms_db": db(rms(audio)),
        "early_rms_db": db(early),
        "late_rms_db": db(late),
        "energy_change_db": db(late) - db(early),
        "percussion_ratio": float(percussion_ratio),
        "onset_strength": onset_mean,
        "chroma": chroma_vector.tolist()
    }


def read_boundaries(path, gain=1.0):

    with sf.SoundFile(path) as source:

        sample_rate = source.samplerate

        count = min(
            source.frames,
            round(
                BOUNDARY_SECONDS * sample_rate
            )
        )

        head = source.read(
            count,
            dtype="float32",
            always_2d=True
        )

        source.seek(
            source.frames - count
        )

        tail = source.read(
            count,
            dtype="float32",
            always_2d=True
        )

        total_frames = source.frames

    head *= gain
    tail *= gain

    trim_start = detect_silence(
        head,
        sample_rate
    )

    trim_end = detect_silence(
        tail,
        sample_rate,
        reverse=True
    )

    start_frames = round(
        trim_start * sample_rate
    )

    end_frames = round(
        trim_end * sample_rate
    )

    head = head[start_frames:]

    if end_frames:
        tail = tail[:-end_frames]

    return {
        "sample_rate": sample_rate,
        "total_frames": total_frames,
        "trim_start_frames": start_frames,
        "trim_end_frames": end_frames,
        "trim_start_seconds": (
            start_frames / sample_rate
        ),
        "trim_end_seconds": (
            end_frames / sample_rate
        ),
        "head": head,
        "tail": tail,
        "head_features": analyze_boundary(
            head,
            sample_rate
        ),
        "tail_features": analyze_boundary(
            tail,
            sample_rate
        )
    }


def crossfade(left, right, curve="equal_power"):

    if left.shape != right.shape:
        raise ValueError(
            "Crossfade shape mismatch."
        )

    if len(left) == 0:
        return left

    t = np.linspace(
        0,
        1,
        len(left),
        dtype=np.float32
    )[:, None]

    if curve == "equal_power":

        fade_out = np.cos(
            t * np.pi / 2
        )

        fade_in = np.sin(
            t * np.pi / 2
        )

    elif curve == "linear":

        fade_out = 1 - t
        fade_in = t

    else:

        raise ValueError(
            f"Unknown curve: {curve}"
        )

    return (
        left * fade_out
        + right * fade_in
    )


def harmonic_similarity(left, right):

    a = np.asarray(
        left["chroma"],
        dtype=np.float64
    )

    b = np.asarray(
        right["chroma"],
        dtype=np.float64
    )

    denominator = (
        np.linalg.norm(a)
        * np.linalg.norm(b)
    )

    if denominator <= EPS:
        return 0.5

    return float(
        np.clip(
            np.dot(a, b) / denominator,
            0,
            1
        )
    )


def evaluate_candidate(
    left,
    right,
    sample_rate,
    seconds,
    curve
):

    n = round(
        seconds * sample_rate
    )

    context = sample_rate

    if (
        n <= 0
        or len(left) < n + context
        or len(right) < n + context
    ):

        return None

    a = left[-n:]
    b = right[:n]

    mixed = crossfade(
        a,
        b,
        curve
    )

    before = left[
        -n-context:-n
    ]

    after = right[
        n:n+context
    ]

    levels = frame_rms(
        mixed,
        sample_rate,
        seconds=0.25
    )

    level_db = 20 * np.log10(
        np.maximum(levels, EPS)
    )

    reference_db = min(
        db(rms(before)),
        db(rms(after))
    )

    low_db = float(
        np.percentile(level_db, 20)
    )

    energy_gap = float(
        np.clip(
            (reference_db - low_db) / 12,
            0,
            1
        )
    )

    sequence = np.concatenate([
        before,
        mixed,
        after
    ])

    sequence_levels = frame_rms(
        sequence,
        sample_rate,
        seconds=0.25
    )

    sequence_db = 20 * np.log10(
        np.maximum(
            sequence_levels,
            EPS
        )
    )

    jumps = np.abs(
        np.diff(sequence_db)
    )

    energy_jump = float(
        np.clip(
            np.percentile(jumps, 90) / 10,
            0,
            1
        )
    ) if len(jumps) else 0.0

    a_features = analyze_boundary(
        a,
        sample_rate
    )

    b_features = analyze_boundary(
        b,
        sample_rate
    )

    a_levels = frame_rms(
        a,
        sample_rate,
        seconds=0.25
    )

    b_levels = frame_rms(
        b,
        sample_rate,
        seconds=0.25
    )

    t = np.linspace(
        0,
        1,
        len(a_levels)
    )

    if curve == "equal_power":

        a_levels *= np.cos(
            t * np.pi / 2
        )

        b_levels *= np.sin(
            t * np.pi / 2
        )

    else:

        a_levels *= 1 - t
        b_levels *= t

    overlap = float(
        np.mean(
            2 * np.minimum(
                a_levels,
                b_levels
            )
            / (
                a_levels
                + b_levels
                + EPS
            )
        )
    )

    harmony = harmonic_similarity(
        a_features,
        b_features
    )

    harmonic_conflict = (
        (1 - harmony)
        * overlap
    )

    rhythmic_conflict = (
        math.sqrt(
            a_features["percussion_ratio"]
            * b_features["percussion_ratio"]
        )
        * overlap
    )

    overlap_penalty = (
        seconds
        / max(CROSSFADE_CANDIDATES)
        * overlap
    )

    components = {
        "energy_gap": energy_gap,
        "energy_jump": energy_jump,
        "harmonic_conflict": harmonic_conflict,
        "rhythmic_conflict": rhythmic_conflict,
        "overlap_penalty": overlap_penalty
    }

    cost = sum(
        WEIGHTS[key] * value
        for key, value in components.items()
    )

    return {
        "crossfade_seconds": float(seconds),
        "crossfade_frames": n,
        "curve": curve,
        "cost": float(cost),
        "harmonic_similarity": harmony,
        "overlap": overlap,
        "components": components
    }


def plan_transition(left, right):

    if (
        left["sample_rate"]
        != right["sample_rate"]
    ):

        raise ValueError(
            "Sample rate mismatch."
        )

    sample_rate = left["sample_rate"]

    candidates = []

    for seconds in CROSSFADE_CANDIDATES:

        for curve in (
            "equal_power",
            "linear"
        ):

            result = evaluate_candidate(
                left["tail"],
                right["head"],
                sample_rate,
                seconds,
                curve
            )

            if result is not None:
                candidates.append(result)

    if not candidates:

        raise ValueError(
            "No feasible transition."
        )

    candidates.sort(
        key=lambda item: (
            item["cost"],
            item["crossfade_seconds"]
        )
    )

    baseline = next(
        (
            item
            for item in candidates
            if (
                item["crossfade_seconds"] == 3
                and item["curve"] == "equal_power"
            )
        ),
        None
    )

    return {
        "selected": candidates[0],
        "baseline": baseline,
        "candidates": candidates
    }
