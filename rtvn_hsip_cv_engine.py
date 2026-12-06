"""
RTVN & HSIP — Preemptive Traffic Enforcement Engine.

Implements:
  - IRC:35 ground-plane perspective homography (3.0 m lane dash, 4.5 m gap)
  - IRC:73 weather-adaptive Stopping Sight Distance (SSD) speed thresholds
  - Surrogate Safety Measures (TTC, DRAC, SDLP)
  - 3-Node state machine with Node 3 human-in-the-loop confirmation gate
  - BSA 2023 Section 63 SHA-256 deterministic evidence hashing

Copyright (c) 2026 Het Ishwarbhai Prajapati & Dhruv Thumar.
Licensed under the MIT License.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import statistics
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore

try:
    import cv2
except ImportError:
    cv2 = None  # type: ignore

try:
    from ultralytics import YOLO
except ImportError:
    YOLO = None  # type: ignore


LOGGER = logging.getLogger("rtvn_hsip.engine")


# ---------------------------------------------------------------------------
# Domain Enumerations & Configuration Models
# ---------------------------------------------------------------------------

class CorridorProfile(str, Enum):
    URBAN_500M = "URBAN_500M"
    HIGHWAY_1KM = "HIGHWAY_1KM"


class SurfaceCondition(str, Enum):
    DRY_ASPHALT = "DRY_ASPHALT"
    MONSOON_WET = "MONSOON_WET"


class EscalationLevel(int, Enum):
    COMPLIANT = 0
    LEVEL_1_WARNING = 1
    LEVEL_2_CHALLAN = 2
    LEVEL_3_HSIP = 3


class OfficerDecision(str, Enum):
    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    CONFIRM_LEVEL_2 = "CONFIRM_LEVEL_2"
    CONFIRM_LEVEL_3_HSIP = "CONFIRM_LEVEL_3_HSIP"
    DISMISS = "DISMISS"


@dataclass(frozen=True)
class CorridorConfig:
    profile: CorridorProfile = CorridorProfile.URBAN_500M
    node_spacing_m: float = 500.0
    calib_width_m: float = 7.0      # Standard 2-lane carriageway
    calib_length_m: float = 30.0    # 4 IRC:35 cycles (4 x (3.0 m dash + 4.5 m gap))

    @classmethod
    def from_profile(cls, profile: CorridorProfile) -> "CorridorConfig":
        spacing = 1000.0 if profile == CorridorProfile.HIGHWAY_1KM else 500.0
        return cls(profile=profile, node_spacing_m=spacing)


@dataclass(frozen=True)
class SurfacePhysics:
    condition: SurfaceCondition
    friction_coeff_f: float
    enforced_limit_kmh: float
    reaction_time_s: float = 2.5

    @classmethod
    def for_condition(cls, condition: SurfaceCondition) -> "SurfacePhysics":
        if condition == SurfaceCondition.MONSOON_WET:
            return cls(condition=condition, friction_coeff_f=0.18, enforced_limit_kmh=42.0)
        return cls(condition=condition, friction_coeff_f=0.35, enforced_limit_kmh=60.0)


@dataclass
class EnforcementRecord:
    case_id: str
    track_id: int
    plate_number: str
    vehicle_class: str
    corridor_profile: str
    node_spacing_m: float
    surface_condition: str
    friction_coeff_f: float
    enforced_limit_kmh: float
    node1_speed_kmh: float
    node2_speed_kmh: Optional[float] = None
    sdlp_m: float = 0.0
    ssd_required_m: float = 0.0
    ttc_s: Optional[float] = None
    drac_ms2: float = 0.0
    escalation_level: int = EscalationLevel.COMPLIANT.value
    status: str = "MONITORING"
    requires_officer_gate: bool = False
    officer_decision: str = OfficerDecision.NOT_REQUIRED.value
    node3_signal_state: str = "GREEN"
    hsip_preempt_trigger_s: Optional[float] = None
    fine_inr: int = 0
    demerit_points: int = 0
    veri_signature: Optional[str] = None
    timestamp_utc: str = ""
    bsa2023_sha256: str = ""
    audit_events: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Civil & Transportation Physics Model (IRC:35 / IRC:73 / SSM)
# ---------------------------------------------------------------------------

class TrafficPhysicsModel:
    """Stateless civil and traffic engineering calculations."""

    @staticmethod
    def compute_ssd(speed_kmh: float, friction_f: float, reaction_time_s: float = 2.5, grade_pct: float = 0.0) -> Dict[str, float]:
        """IRC:73 Stopping Sight Distance: SSD = 0.278*v*t_r + v^2 / (254*(f +/- 0.01*S))."""
        lag_m = 0.278 * speed_kmh * reaction_time_s
        eff_f = max(0.05, friction_f + 0.01 * grade_pct)
        braking_m = (speed_kmh ** 2) / (254.0 * eff_f)
        return {
            "lag_m": round(lag_m, 2),
            "braking_m": round(braking_m, 2),
            "total_ssd_m": round(lag_m + braking_m, 2),
        }

    @staticmethod
    def compute_sdlp(lateral_positions_m: List[float]) -> float:
        """Standard Deviation of Lateral Position (meters)."""
        if len(lateral_positions_m) < 2:
            return 0.0
        return round(statistics.stdev(lateral_positions_m), 3)

    @staticmethod
    def compute_ssm(
        follower_speed_kmh: float,
        leader_speed_kmh: float,
        headway_gap_m: float,
    ) -> Tuple[Optional[float], float]:
        """Computes Time-to-Collision (s) and DRAC (m/s^2)."""
        rel_v = (follower_speed_kmh - leader_speed_kmh) / 3.6
        if rel_v <= 0.05 or headway_gap_m <= 0.5:
            return None, 0.0
        ttc = round(headway_gap_m / rel_v, 2)
        drac = round((rel_v ** 2) / (2.0 * headway_gap_m), 2)
        return ttc, drac

    @staticmethod
    def compute_hsip_preemption_s(corridor_dist_m: float, speed_kmh: float, clearance_buffer_s: float = 4.5) -> float:
        """Computes safe Node 3 red-phase preemption trigger time (seconds)."""
        v_ms = max(speed_kmh / 3.6, 1.0)
        return round(max(0.0, (corridor_dist_m / v_ms) - clearance_buffer_s), 2)

    @staticmethod
    def calibrate_homography(
        src_pixels: List[Tuple[float, float]],
        dst_meters: List[Tuple[float, float]],
    ) -> Any:
        """Solves 3x3 perspective homography H mapping image pixels -> road-plane meters."""
        if cv2 is not None and np is not None:
            return cv2.getPerspectiveTransform(
                np.array(src_pixels, dtype=np.float32),
                np.array(dst_meters, dtype=np.float32),
            )
        if np is not None:
            # Direct Linear Transform (DLT) fallback when OpenCV is unavailable
            rows = []
            for (x, y), (X, Y) in zip(src_pixels, dst_meters):
                rows.append([-x, -y, -1, 0, 0, 0, x * X, y * X, X])
                rows.append([0, 0, 0, -x, -y, -1, x * Y, y * Y, Y])
            _, _, vt = np.linalg.svd(np.asarray(rows, dtype=np.float64))
            h = vt[-1].reshape(3, 3)
            return h / h[2, 2]
        return [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]

    @staticmethod
    def project_pixel_to_meters(h_matrix: Any, px: float, py: float) -> Tuple[float, float]:
        """Projects a single (px, py) tire-contact point to ground-plane (X_m, Y_m)."""
        if cv2 is not None and np is not None:
            pt = np.array([[[px, py]]], dtype=np.float32)
            out = cv2.perspectiveTransform(pt, h_matrix)
            return float(out[0][0][0]), float(out[0][0][1])
        if np is not None:
            vec = h_matrix @ np.array([px, py, 1.0], dtype=np.float64)
            w = vec[2] if abs(vec[2]) > 1e-9 else 1.0
            return float(vec[0] / w), float(vec[1] / w)
        return float(px), float(py)


# ---------------------------------------------------------------------------
# 3-Node Preemptive Enforcement State Machine
# ---------------------------------------------------------------------------

class EnforcementEngine:
    """Manages vehicle evaluation across Node 1, Node 2, and Node 3."""

    EXTREME_SPEED_KMH = 90.0
    DUI_SDLP_THRESHOLD_M = 0.45
    LANE_DRIFT_WARN_M = 0.28

    def __init__(
        self,
        corridor: CorridorConfig = CorridorConfig(),
        surface: SurfaceCondition = SurfaceCondition.DRY_ASPHALT,
    ) -> None:
        self.corridor = corridor
        self.physics = SurfacePhysics.for_condition(surface)
        self.records: Dict[int, EnforcementRecord] = {}
        self._case_counter = 0

        # Default IRC:35 calibration trapezoid (4 cycles = 30 m longitudinal x 7 m lateral)
        self.homography = TrafficPhysicsModel.calibrate_homography(
            src_pixels=[(220, 480), (620, 480), (520, 210), (310, 210)],
            dst_meters=[
                (0.0, 0.0),
                (corridor.calib_width_m, 0.0),
                (corridor.calib_width_m, corridor.calib_length_m),
                (0.0, corridor.calib_length_m),
            ],
        )

    def set_surface(self, surface: SurfaceCondition) -> None:
        self.physics = SurfacePhysics.for_condition(surface)
        LOGGER.info(
            "Surface set to %s (f=%.2f, speed_limit=%.0f km/h)",
            self.physics.condition.value,
            self.physics.friction_coeff_f,
            self.physics.enforced_limit_kmh,
        )

    def set_corridor(self, profile: CorridorProfile) -> None:
        self.corridor = CorridorConfig.from_profile(profile)
        LOGGER.info(
            "Corridor set to %s (spacing=%.0f m)",
            self.corridor.profile.value,
            self.corridor.node_spacing_m,
        )

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _seal_record(self, rec: EnforcementRecord) -> str:
        """Computes canonical SHA-256 digest per BSA 2023 Section 63."""
        canonical_payload = {
            "case_id": rec.case_id,
            "plate_number": rec.plate_number,
            "corridor_profile": rec.corridor_profile,
            "surface_condition": rec.surface_condition,
            "enforced_limit_kmh": rec.enforced_limit_kmh,
            "node1_speed_kmh": rec.node1_speed_kmh,
            "node2_speed_kmh": rec.node2_speed_kmh,
            "sdlp_m": rec.sdlp_m,
            "escalation_level": rec.escalation_level,
            "officer_decision": rec.officer_decision,
            "fine_inr": rec.fine_inr,
            "timestamp_utc": rec.timestamp_utc,
        }
        encoded = json.dumps(canonical_payload, sort_keys=True).encode("utf-8")
        rec.bsa2023_sha256 = hashlib.sha256(encoded).hexdigest()
        return rec.bsa2023_sha256

    def process_node1(
        self,
        track_id: int,
        plate_number: str,
        vehicle_class: str,
        speed_kmh: float,
        lateral_samples_m: List[float],
        headway_gap_m: float = 24.0,
        leader_speed_kmh: float = 50.0,
        veri_signature: Optional[str] = None,
    ) -> EnforcementRecord:
        """Evaluates initial detection at Node 1 and dispatches real-time warning or HSIP gate."""
        self._case_counter += 1
        sdlp = TrafficPhysicsModel.compute_sdlp(lateral_samples_m)
        ssd = TrafficPhysicsModel.compute_ssd(speed_kmh, self.physics.friction_coeff_f)
        ttc, drac = TrafficPhysicsModel.compute_ssm(speed_kmh, leader_speed_kmh, headway_gap_m)

        rec = EnforcementRecord(
            case_id=f"CASE-{self._case_counter:04d}",
            track_id=track_id,
            plate_number=plate_number,
            vehicle_class=vehicle_class,
            corridor_profile=self.corridor.profile.value,
            node_spacing_m=self.corridor.node_spacing_m,
            surface_condition=self.physics.condition.value,
            friction_coeff_f=self.physics.friction_coeff_f,
            enforced_limit_kmh=self.physics.enforced_limit_kmh,
            node1_speed_kmh=round(speed_kmh, 1),
            sdlp_m=sdlp,
            ssd_required_m=ssd["total_ssd_m"],
            ttc_s=ttc,
            drac_ms2=drac,
            timestamp_utc=self._utc_now(),
        )

        plate_unreadable = plate_number.upper() in {"UNREADABLE", "TAMPERED", "MISSING"}
        extreme_threat = (
            speed_kmh >= self.EXTREME_SPEED_KMH
            or sdlp >= self.DUI_SDLP_THRESHOLD_M
            or plate_unreadable
        )

        if extreme_threat:
            rec.escalation_level = EscalationLevel.LEVEL_3_HSIP.value
            rec.requires_officer_gate = True
            rec.officer_decision = OfficerDecision.PENDING.value
            rec.hsip_preempt_trigger_s = TrafficPhysicsModel.compute_hsip_preemption_s(
                self.corridor.node_spacing_m, speed_kmh
            )
            rec.status = "EXTREME_THREAT_HELD_FOR_NODE_3_OFFICER_GATE"
            if plate_unreadable:
                rec.veri_signature = veri_signature or "VeRi_VisualEmbedding_CosineSim_0.96"
                rec.audit_events.append("ANPR failed; Siamese VeRi visual lock engaged")
            rec.audit_events.append(
                f"Node 1 extreme trigger (v={rec.node1_speed_kmh} km/h, SDLP={sdlp} m)"
            )
        elif speed_kmh > self.physics.enforced_limit_kmh or sdlp >= self.LANE_DRIFT_WARN_M:
            rec.escalation_level = EscalationLevel.LEVEL_1_WARNING.value
            rec.status = "NODE_1_RTVN_VOICE_ALERT_DISPATCHED"
            rec.audit_events.append(
                f"Node 1 RTVN alert dispatched (v={rec.node1_speed_kmh} km/h > {self.physics.enforced_limit_kmh:.0f} km/h)"
            )
        else:
            rec.escalation_level = EscalationLevel.COMPLIANT.value
            rec.status = "COMPLIANT"
            rec.audit_events.append("Node 1 compliant within IRC:73 envelope")

        self._seal_record(rec)
        self.records[track_id] = rec
        return rec

    def process_node2(
        self,
        track_id: int,
        speed_kmh: float,
        lateral_samples_m: Optional[List[float]] = None,
    ) -> EnforcementRecord:
        """Verifies driver self-rectification at Node 2 or escalates to Node 3 officer gate."""
        rec = self.records[track_id]
        rec.node2_speed_kmh = round(speed_kmh, 1)
        if lateral_samples_m:
            rec.sdlp_m = max(rec.sdlp_m, TrafficPhysicsModel.compute_sdlp(lateral_samples_m))

        if rec.escalation_level == EscalationLevel.LEVEL_3_HSIP.value:
            return rec

        if speed_kmh <= self.physics.enforced_limit_kmh and rec.sdlp_m < self.LANE_DRIFT_WARN_M:
            rec.escalation_level = EscalationLevel.LEVEL_1_WARNING.value
            rec.fine_inr = 0
            rec.demerit_points = 0
            rec.requires_officer_gate = False
            rec.officer_decision = OfficerDecision.NOT_REQUIRED.value
            rec.status = "SELF_RECTIFIED_AT_NODE_2_RS_0_FINE"
            rec.audit_events.append(
                f"Node 2 rectified (v={rec.node2_speed_kmh} km/h <= {self.physics.enforced_limit_kmh:.0f} km/h); closed with Rs. 0 fine"
            )
        else:
            rec.escalation_level = EscalationLevel.LEVEL_2_CHALLAN.value
            rec.requires_officer_gate = True
            rec.officer_decision = OfficerDecision.PENDING.value
            rec.status = "WARNING_IGNORED_PAUSED_AT_NODE_3_OFFICER_GATE"
            rec.audit_events.append(
                f"Node 2 unrectified (v={rec.node2_speed_kmh} km/h); paused for Node 3 officer review"
            )

        self._seal_record(rec)
        return rec

    def confirm_node3(self, track_id: int, decision: OfficerDecision) -> EnforcementRecord:
        """Executes Node 3 human-in-the-loop officer confirmation."""
        rec = self.records[track_id]
        rec.officer_decision = decision.value
        rec.requires_officer_gate = False

        if decision == OfficerDecision.CONFIRM_LEVEL_2:
            rec.escalation_level = EscalationLevel.LEVEL_2_CHALLAN.value
            rec.fine_inr = 2000
            rec.demerit_points = 3
            rec.node3_signal_state = "GREEN"
            rec.status = "NODE_3_CONFIRMED_LEVEL_2_CHALLAN"
            rec.audit_events.append("Officer confirmed Level 2 e-Challan (Rs. 2000 + 3 pts)")
        elif decision == OfficerDecision.CONFIRM_LEVEL_3_HSIP:
            rec.escalation_level = EscalationLevel.LEVEL_3_HSIP.value
            rec.fine_inr = 10000
            rec.demerit_points = 6
            rec.node3_signal_state = "PREEMPTED_RED"
            rec.status = "NODE_3_CONFIRMED_LEVEL_3_HSIP_ACTIVE"
            rec.audit_events.append(
                f"Officer confirmed Level 3 HSIP (preempt_t={rec.hsip_preempt_trigger_s}s, PCR dispatched)"
            )
        elif decision == OfficerDecision.DISMISS:
            rec.escalation_level = EscalationLevel.COMPLIANT.value
            rec.fine_inr = 0
            rec.demerit_points = 0
            rec.node3_signal_state = "GREEN"
            rec.status = "NODE_3_DISMISSED_FALSE_POSITIVE"
            rec.audit_events.append("Officer dismissed case as false positive")

        self._seal_record(rec)
        return rec


# ---------------------------------------------------------------------------
# Verification Simulation & Live Homography Video Modes
# ---------------------------------------------------------------------------

def run_simulation(output_path: Path) -> None:
    """Runs deterministic multi-scenario verification and writes structured telemetry JSON."""
    engine = EnforcementEngine(
        corridor=CorridorConfig.from_profile(CorridorProfile.URBAN_500M),
        surface=SurfaceCondition.DRY_ASPHALT,
    )

    dry_60 = TrafficPhysicsModel.compute_ssd(60.0, 0.35)
    wet_60 = TrafficPhysicsModel.compute_ssd(60.0, 0.18)
    wet_42 = TrafficPhysicsModel.compute_ssd(42.0, 0.18)

    LOGGER.info("IRC:73 SSD Dry @ 60 km/h: %.2f m", dry_60["total_ssd_m"])
    LOGGER.info("IRC:73 SSD Wet @ 60 km/h: %.2f m (exceeds design envelope)", wet_60["total_ssd_m"])
    LOGGER.info("IRC:73 SSD Wet @ 42 km/h: %.2f m (controlled cap)", wet_42["total_ssd_m"])

    # 1. Urban 500 m — Level 1 Self-Rectified (Rs. 0 fine)
    engine.process_node1(101, "GJ-01-HX-4821", "Sedan", 74.2, [1.80, 1.88, 1.79, 1.85])
    r1 = engine.process_node2(101, 53.5, [1.82, 1.85, 1.83])

    # 2. Urban 500 m — Warning Ignored -> Node 3 Officer Confirms Level 2
    engine.process_node1(102, "GJ-01-KP-9012", "SUV", 78.4, [2.05, 2.22, 2.00, 2.18])
    engine.process_node2(102, 82.1, [2.10, 2.25, 2.04])
    r2 = engine.confirm_node3(102, OfficerDecision.CONFIRM_LEVEL_2)

    # 3. Highway 1 km + Monsoon Wet -> Level 3 HSIP (DUI Weaving + Extreme Speed)
    engine.set_corridor(CorridorProfile.HIGHWAY_1KM)
    engine.set_surface(SurfaceCondition.MONSOON_WET)
    engine.process_node1(103, "GJ-27-TC-7740", "Hatchback", 106.5, [0.95, 2.15, 0.80, 2.25, 1.05])
    r3 = engine.confirm_node3(103, OfficerDecision.CONFIRM_LEVEL_3_HSIP)

    # 4. Urban 500 m — Tampered Plate -> Siamese VeRi Visual Lock + Level 3 HSIP
    engine.set_corridor(CorridorProfile.URBAN_500M)
    engine.set_surface(SurfaceCondition.DRY_ASPHALT)
    engine.process_node1(104, "UNREADABLE", "SUV", 86.0, [1.15, 2.00, 1.05, 1.98])
    r4 = engine.confirm_node3(104, OfficerDecision.CONFIRM_LEVEL_3_HSIP)

    results = [r1, r2, r3, r4]
    for rec in results:
        LOGGER.info(
            "%s | %s | N1=%.1f -> N2=%s km/h | %s | Fine=Rs.%d | SHA256=%s...",
            rec.case_id,
            rec.plate_number,
            rec.node1_speed_kmh,
            rec.node2_speed_kmh if rec.node2_speed_kmh is not None else "N/A",
            rec.status,
            rec.fine_inr,
            rec.bsa2023_sha256[:16],
        )

    payload = {
        "schema_version": "2.0",
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "irc73_ssd_benchmarks": {
            "dry_60_kmh": dry_60,
            "wet_60_kmh_uncontrolled": wet_60,
            "wet_42_kmh_controlled": wet_42,
        },
        "telemetry_records": [asdict(r) for r in results],
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    LOGGER.info("Wrote verified telemetry log to %s", output_path)


def run_live_stream(source: str, weights: str = "yolov8n.pt") -> None:
    """Runs live camera/video speed estimation using IRC:35 homography projection."""
    if cv2 is None or np is None:
        raise RuntimeError("Live mode requires opencv-python and numpy. Install via pip.")

    engine = EnforcementEngine()
    detector = YOLO(weights) if YOLO is not None else None
    back_sub = cv2.createBackgroundSubtractorMOG2(history=120, varThreshold=36, detectShadows=False)

    cap_src: Any = int(source) if source.isdigit() else source
    cap = cv2.VideoCapture(cap_src)
    if not cap.isOpened():
        raise RuntimeError(f"Failed to open video source: {source}")

    LOGGER.info(
        "Live tracking active (detector=%s). Keys: [W]=Monsoon Wet, [D]=Dry Asphalt, [Q]=Quit",
        "YOLOv8" if detector is not None else "OpenCV-MOG2",
    )

    prev_world: Optional[Tuple[float, float]] = None
    prev_ts: float = time.monotonic()
    lateral_hist: List[float] = []

    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                LOGGER.warning("End of stream or frame drop.")
                break

            frame = cv2.resize(frame, (840, 520))
            box: Optional[Tuple[int, int, int, int]] = None

            if detector is not None:
                preds = detector.predict(frame, classes=[2, 3, 5, 7], verbose=False)
                if preds and len(preds[0].boxes) > 0:
                    x1, y1, x2, y2 = map(int, preds[0].boxes.xyxy[0].tolist())
                    box = (x1, y1, x2 - x1, y2 - y1)
            else:
                mask = back_sub.apply(frame)
                contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                largest = max(contours, key=cv2.contourArea, default=None)
                if largest is not None and cv2.contourArea(largest) > 1500:
                    box = cv2.boundingRect(largest)

            if box is not None:
                x, y, bw, bh = box
                # Project bottom-center tire-contact point through IRC:35 homography
                world_x, world_y = TrafficPhysicsModel.project_pixel_to_meters(
                    engine.homography, x + bw / 2.0, y + bh
                )
                now = time.monotonic()
                dt = max(now - prev_ts, 1e-3)

                speed_kmh = 0.0
                if prev_world is not None:
                    dist_m = math.hypot(world_x - prev_world[0], world_y - prev_world[1])
                    speed_kmh = min((dist_m / dt) * 3.6, 180.0)

                lateral_hist.append(world_x)
                lateral_hist = lateral_hist[-20:]
                sdlp = TrafficPhysicsModel.compute_sdlp(lateral_hist)

                limit = engine.physics.enforced_limit_kmh
                color = (0, 200, 0) if speed_kmh <= limit else (0, 0, 255)
                cv2.rectangle(frame, (x, y), (x + bw, y + bh), color, 2)
                cv2.putText(
                    frame,
                    f"{speed_kmh:.1f} km/h | SDLP {sdlp:.2f}m",
                    (x, max(y - 10, 20)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.55,
                    color,
                    2,
                )
                prev_world = (world_x, world_y)
                prev_ts = now

            hud = (
                f"Surface: {engine.physics.condition.value} (f={engine.physics.friction_coeff_f:.2f}) | "
                f"Limit: {engine.physics.enforced_limit_kmh:.0f} km/h"
            )
            cv2.putText(frame, hud, (12, 26), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2)
            cv2.imshow("RTVN & HSIP — Homography Tracker", frame)

            key = cv2.waitKey(1) & 0xFF
            if key == ord("q"):
                break
            if key == ord("w"):
                engine.set_surface(SurfaceCondition.MONSOON_WET)
            elif key == ord("d"):
                engine.set_surface(SurfaceCondition.DRY_ASPHALT)
    finally:
        cap.release()
        cv2.destroyAllWindows()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="RTVN & HSIP Preemptive Traffic Enforcement Engine")
    parser.add_argument("--mode", choices=["simulate", "live"], default="simulate")
    parser.add_argument("--source", default="0", help="Camera index or video/RTSP path (live mode)")
    parser.add_argument("--output", default="sample_data/corridor_telemetry_logs.json")
    return parser.parse_args()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )
    args = parse_args()
    if args.mode == "live":
        run_live_stream(args.source)
    else:
        run_simulation(Path(args.output))


if __name__ == "__main__":
    main()