"""Pluggable gate around the trained signal model.

The model only gets a live veto when its saved artifact declares `eligible` —
i.e. verified out-of-sample accuracy above the owner's 50% bar and enough samples.
Until then it scores in shadow (logged, no veto).
"""

from __future__ import annotations

import json
import math
from pathlib import Path


class TrainedGate:
    def __init__(self, path: str, min_probability: float = 0.4, min_accuracy: float = 0.5, min_samples: int = 300):
        self.path = path
        self.min_probability = float(min_probability)
        self.model: dict | None = None
        self.eligible = False
        self.threshold = self.min_probability
        try:
            self.model = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.model = None
            return
        self.features = self.model.get("features") or []
        try:
            self.mean = [float(x) for x in self.model["mean"]]
            self.std = [float(x) for x in self.model["std"]]
            self.weights = [float(x) for x in self.model["weights"]]
        except (KeyError, TypeError, ValueError):
            self.model = None
            return
        if "threshold" in self.model:
            self.threshold = max(self.min_probability, float(self.model["threshold"]))
        accuracy = self.model.get("accuracy")
        samples = self.model.get("accuracy_samples")
        # Older artifacts (pre auto-activation) lack these fields; read the
        # metrics sidecar written by the training script instead.
        if accuracy is None or samples is None:
            try:
                metrics_path = Path(str(path).replace(".json", "_metrics.json"))
                metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
                if accuracy is None:
                    accuracy = metrics.get("gated_win_rate")
                if samples is None:
                    samples = metrics.get("gated_n")
            except (OSError, ValueError):
                pass
        self.accuracy = float(accuracy) if accuracy is not None else None
        self.samples = int(samples) if samples is not None else None
        auto = (self.accuracy or 0.0) > min_accuracy and (self.samples or 0) >= min_samples
        flagged = self.model.get("eligible")
        self.eligible = auto if flagged is None else (bool(flagged) and auto)

    def predict(self, feats: list[float]) -> float:
        if self.model is None or len(feats) != len(self.mean):
            return 0.5
        z = self.weights[0]
        for i, x in enumerate(feats):
            std = self.std[i] if self.std[i] else 1.0
            z += self.weights[i + 1] * ((float(x) - self.mean[i]) / std)
        z = max(-30.0, min(30.0, z))
        return 1.0 / (1.0 + math.exp(-z))
