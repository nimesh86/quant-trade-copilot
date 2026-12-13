"""Live, closed-candle inference for the self_engine meta-labeler."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

import pandas as pd

from self_engine.setups import detect_setups


ARTIFACTS_DIR = Path(__file__).resolve().parent / "artifacts"


def list_meta_models() -> list[Dict[str, str]]:
    """Return loadable CatBoost meta-labeler artifacts and their sidecars."""
    out = []
    for path in sorted(ARTIFACTS_DIR.glob("meta_catboost_*.cbm")):
        meta_path = path.with_name(f"{path.stem}_meta.json")
        label = path.name
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text())
                label = f"{path.name} · {meta.get('symbol', 'NIFTY')} · T{meta.get('target_pts', '?')}/SL{meta.get('sl_pts', '?')}"
            except Exception:
                pass
        out.append({"filename": path.name, "label": label})
    return out


class LiveMetaModel:
    """Loads one saved CatBoost model and scores the latest completed spot candle."""

    def __init__(self):
        self.path: Optional[Path] = None
        self.model: Any = None
        self.features: list[str] = []
        self.meta: Dict[str, Any] = {}

    def _load(self, filename: str) -> None:
        path = (ARTIFACTS_DIR / Path(filename).name).resolve()
        if path.parent != ARTIFACTS_DIR.resolve() or path.suffix != ".cbm" or not path.is_file():
            raise FileNotFoundError(f"CatBoost model not found: {filename}")
        if self.path == path and self.model is not None:
            return
        from catboost import CatBoostClassifier

        model = CatBoostClassifier()
        model.load_model(str(path))
        meta_path = path.with_name(f"{path.stem}_meta.json")
        meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
        features = meta.get("features")
        if not isinstance(features, list) or not features:
            features = list(getattr(model, "feature_names_", []) or [])
        if not features:
            raise ValueError(f"No feature schema found for {path.name}")
        self.path, self.model, self.features, self.meta = path, model, list(features), meta

    def score_latest(self, bars: list[Dict[str, Any]], filename: str) -> Dict[str, Any]:
        self._load(filename)
        if len(bars) < 60:
            return {"status": "warming_up", "message": f"Waiting for candle history ({len(bars)}/60)", "direction": None}
        df = pd.DataFrame(bars)
        ts = pd.to_datetime(df["timestamp"], errors="coerce")
        if ts.dt.tz is not None:
            ts = ts.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
        df["timestamp"] = ts
        for col in ("open", "high", "low", "close", "volume"):
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.dropna(subset=["timestamp", "open", "high", "low", "close"]).sort_values("timestamp").reset_index(drop=True)
        if df.empty:
            return {"status": "warming_up", "message": "Waiting for valid spot candles", "direction": None}
        setups = detect_setups(df)
        last_idx = len(df) - 1
        candidate = setups[setups["bar_idx"] == last_idx]
        if candidate.empty:
            return {"status": "scanning", "message": "No setup on the latest completed candle", "direction": None, "timestamp": df.iloc[-1]["timestamp"].isoformat()}
        row = candidate.iloc[[-1]]
        missing = [c for c in self.features if c not in row.columns]
        if missing:
            raise ValueError(f"Model features unavailable: {', '.join(missing)}")
        probability = float(self.model.predict_proba(row[self.features].astype(float))[0, 1])
        direction = "CALL" if int(row.iloc[0]["setup_dir"]) == 1 else "PUT"
        return {
            "status": "signal",
            "direction": direction,
            "probability": probability,
            "setup": str(row.iloc[0].get("setup_name", "setup")),
            "timestamp": pd.Timestamp(row.iloc[0]["timestamp"]).isoformat(),
            "spot": float(row.iloc[0]["close"]),
        }
