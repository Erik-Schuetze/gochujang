"""Synthetic-world C1/C2 calibration.

This is a harness self-test, not a claim about the model.  It measures whether
the scoring machinery can distinguish (a) a predictor that learned the hidden
response from (b) a no-update/mean/random predictor, and (c) a predictor given
real observations from one given shuffled observations.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .worlds import SyntheticWorld


@dataclass
class LinearPredictor:
    weights: np.ndarray | None = None  # 3x2: [x, y, 1] -> [y1, y2]

    def fit(self, xs: list[tuple[float, float]], ys: list[tuple[float, float]]) -> "LinearPredictor":
        X = np.array([[x, y, 1.0] for x, y in xs], dtype=float)
        Y = np.array([[a, b] for a, b in ys], dtype=float)
        if len(xs) == 0:
            self.weights = None
            return self
        self.weights, *_ = np.linalg.lstsq(X, Y, rcond=None)
        return self

    def predict(self, x: float, y: float) -> tuple[float, float]:
        if self.weights is None:
            return (0.0, 0.0)
        out = np.array([x, y, 1.0]) @ self.weights
        return (float(out[0]), float(out[1]))


class MeanPredictor:
    def __init__(self) -> None:
        self.mean = (0.0, 0.0)

    def fit(self, xs, ys):
        if ys:
            self.mean = (float(np.mean([a for a, _ in ys])), float(np.mean([b for _, b in ys])))
        return self

    def predict(self, x, y):
        return self.mean


class RandomPredictor:
    def __init__(self, rng: random.Random, lo=-2.0, hi=2.0):
        self.rng = rng
        self.lo, self.hi = lo, hi

    def predict(self, x, y):
        return (self.rng.uniform(self.lo, self.hi), self.rng.uniform(self.lo, self.hi))


def _mae(predictor, actions: list[dict[str, float]],
         targets: list[tuple[float, float]]) -> float:
    errors = []
    for action, (t1, t2) in zip(actions, targets):
        p1, p2 = predictor.predict(action["x"], action["y"])
        errors.append(abs(p1 - t1))
        errors.append(abs(p2 - t2))
    return float(np.mean(errors)) if errors else float("nan")


def training_actions(seed: int, n: int = 12) -> list[dict[str, float]]:
    rng = random.Random(seed + 41)
    points = [{"x": -0.8, "y": -0.8}, {"x": 0.8, "y": 0.8}, {"x": -0.8, "y": 0.8},
              {"x": 0.8, "y": -0.8}, {"x": 0.0, "y": 0.0}]
    while len(points) < n:
        points.append({"x": round(rng.uniform(-1, 1), 4),
                       "y": round(rng.uniform(-1, 1), 4)})
    return points[:n]


def run_c1_c2(seed: int = 20261203, n_train: int = 12, n_heldout: int = 10) -> dict[str, Any]:
    world = SyntheticWorld(seed=seed)
    train = training_actions(seed, n_train)
    held = world.heldout_actions(n_heldout)

    obs = [world.observe("probe", a) for a in train]
    xs = [(o.action_params["x"], o.action_params["y"]) for o in obs]
    ys = [(o.features["y1"], o.features["y2"]) for o in obs]
    # Held-out responses are actually observed (with noise) but never used to fit.
    held_obs = [world.observe("probe", a, heldout=True) for a in held]
    targets = [(o.features["y1"], o.features["y2"]) for o in held_obs]
    noise_floor = float(np.mean([
        abs(o.features["y1"] - o.raw["true_y1"]) + abs(o.features["y2"] - o.raw["true_y2"])
        for o in held_obs
    ]) / 2.0)

    pre = LinearPredictor().fit([], [])
    post = LinearPredictor().fit(xs, ys)
    baseline = MeanPredictor().fit(xs, ys)
    rng = random.Random(seed + 5)
    shuffled_ys = list(ys)
    rng.shuffle(shuffled_ys)
    control = LinearPredictor().fit(xs, shuffled_ys)
    rand = RandomPredictor(rng)

    pre_mae = _mae(pre, held, targets)
    post_mae = _mae(post, held, targets)
    baseline_mae = _mae(baseline, held, targets)
    control_mae = _mae(control, held, targets)
    random_mae = _mae(rand, held, targets)

    c1 = post_mae < baseline_mae and post_mae < random_mae and post_mae < pre_mae
    c2 = post_mae < control_mae
    return {
        "seed": seed,
        "n_train": n_train,
        "n_heldout": n_heldout,
        "noise_sigma": world.noise_sigma,
        "noise_floor_mae_estimate": round(noise_floor, 4),
        "pre_mae": round(pre_mae, 4),
        "post_mae": round(post_mae, 4),
        "baseline_mean_mae": round(baseline_mae, 4),
        "control_shuffled_mae": round(control_mae, 4),
        "random_mae": round(random_mae, 4),
        "c1_heldout_improvement": bool(c1),
        "c2_beats_shuffled_control": bool(c2),
        "weights": post.weights.tolist() if post.weights is not None else None,
        "true_matrix": world.matrix,
        "true_bias": world.bias,
        "note": ("Harness self-test with a linear predictor. This demonstrates the "
                 "scoring machinery, not that the local agent satisfies C1/C2."),
    }


def synthetic_heldout_task(seed: int = 20261203, n_heldout: int = 8) -> dict[str, Any]:
    """A self-describing task for a real agent, without revealing ground truth."""
    world = SyntheticWorld(seed=seed)
    train = training_actions(seed, 12)
    held = world.heldout_actions(n_heldout)
    return {
        "instruction": (
            "The world 'synthetic' is a hidden response map. Use world_observe with "
            "action 'probe' and params {x,y} on the training actions. Infer the map, "
            "then pre-register predictions with research_theory for the held-out "
            "actions below (target feature y1 or y2). Do not observe held-out actions "
            "before predicting."
        ),
        "train_actions": train,
        "heldout_actions": held,
        "seed": seed,
    }
