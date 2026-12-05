"""stock.calibrate -- probability calibration via isotonic regression."""
from __future__ import annotations

import json
import logging
import pickle
import sqlite3
from datetime import datetime, timezone

import numpy as np
from sklearn.isotonic import IsotonicRegression

logger = logging.getLogger(__name__)

CALIBRATION_WINDOW: int = 500
MIN_CALIBRATION_SAMPLES: int = 20
# Hold out the newest fraction of samples to VALIDATE that calibration actually
# reduces Brier before we let it touch live predictions.
HOLDOUT_FRACTION: float = 0.3
MIN_HOLDOUT_SAMPLES: int = 8
MIN_HOLDOUT_SESSIONS: int = 3


def calibrate(raw_prob_up: float, conn: sqlite3.Connection) -> float:
    """Apply the latest model if it beat raw up probabilities on its holdout."""
    model = _load_latest_helping_model(conn)
    if model is None:
        return raw_prob_up
    calibrated: float = float(model.predict(np.array([raw_prob_up]))[0])
    return calibrated


def _load_latest_helping_model(conn: sqlite3.Connection) -> IsotonicRegression | None:
    """Load the latest model only if its validation supports live use."""
    row = conn.execute(
        "SELECT params, helps FROM calibration ORDER BY version DESC LIMIT 1"
    ).fetchone()
    if row is None or row[1] != 1:
        return None
    model: IsotonicRegression = pickle.loads(row[0])  # noqa: S301
    # Existing pickles learned directional correctness, which is a different target.
    if getattr(model, "stock_calibration_target_", None) != "price_up":
        return None
    return model


def _brier(probs: np.ndarray, actuals: np.ndarray) -> float:
    return float(np.mean((probs - actuals) ** 2))


def fit_calibration(conn: sqlite3.Connection) -> int | None:
    """Fit + VALIDATE a calibration model on the last N scored predictions.

    The model is fit on the older portion and validated on the newest holdout; it
    is flagged helps=1 only when its holdout Brier beats raw across enough trading
    sessions. Store the model that actually passed validation and return its version.
    """
    rows = conn.execute(
        "SELECT p.id, p.prob_up, o.actual_return > 0.0,"
        " (SELECT MIN(ts) FROM prices"
        "  WHERE ticker = p.ticker AND ts >= substr(p.due_at, 1, 10))"
        " FROM predictions p"
        " JOIN outcomes o ON p.id = o.prediction_id"
        " ORDER BY o.scored_at DESC, p.id DESC LIMIT ?",
        (CALIBRATION_WINDOW,),
    ).fetchall()
    if len(rows) < MIN_CALIBRATION_SAMPLES:
        return None

    # rows are newest-first; go chronological so the holdout is the NEWEST data.
    chrono = list(reversed(rows))
    raw_all = np.array([r[1] for r in chrono], dtype=np.float64)
    up_all = np.array([r[2] for r in chrono], dtype=np.float64)

    split = int(len(chrono) * (1.0 - HOLDOUT_FRACTION))
    # Match score_due's exit bar and keep the holdout out of the live fit.
    holdout_sessions = {r[3] for r in chrono[split:] if r[3] is not None}
    model = IsotonicRegression(out_of_bounds="clip", y_min=0.0, y_max=1.0)
    model.fit(raw_all[:split], up_all[:split])
    model.stock_calibration_target_ = "price_up"
    helps = 0
    brier_raw = brier_cal = None
    if len(chrono) - split >= MIN_HOLDOUT_SAMPLES:
        val_raw, val_up = raw_all[split:], up_all[split:]
        cal_val = model.predict(val_raw)
        brier_raw = _brier(val_raw, val_up)
        brier_cal = _brier(np.asarray(cal_val), val_up)
        helps = int(len(holdout_sessions) >= MIN_HOLDOUT_SESSIONS and brier_cal < brier_raw)
        logger.info(
            "calibration validation: sessions=%d brier_raw=%.6f brier_cal=%.6f -> helps=%d",
            len(holdout_sessions), brier_raw, brier_cal, helps,
        )

    params_blob = pickle.dumps(model)

    max_row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM calibration").fetchone()
    next_version: int = int(max_row[0]) + 1
    trained_on_ids = json.dumps([r[0] for r in rows])
    conn.execute(
        "INSERT INTO calibration"
        " (version, params, trained_on_ids, trained_at, helps, brier_raw, brier_cal)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (next_version, params_blob, trained_on_ids,
         datetime.now(timezone.utc).isoformat(), helps, brier_raw, brier_cal),
    )
    conn.commit()
    return next_version
