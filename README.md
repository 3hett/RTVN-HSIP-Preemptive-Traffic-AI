# RTVN & HSIP

### Real-Time Violation Notification & High-Speed Interception Protocol

Developed by Het Prajapati · © 2026 Het Prajapati. All Rights Reserved.

A road-safety-driven traffic enforcement prototype demonstrating how unsafe driving can be detected early, communicated to the driver in real time, verified for self-correction, and escalated through a human-in-the-loop officer gate with tamper-evident records.

This repository combines an **interactive front-end corridor simulation** (`index.html` + modular `js/`) with a **Python physics and computer-vision engine** (`rtvn_hsip_cv_engine.py`) implementing the underlying civil engineering calculations.

---

## Problem Statement

Unsafe driving is not just a ticketing problem — it is a timing and feedback problem. Conventional automated enforcement reacts too late, issuing delayed challans after a high-risk maneuver has already passed.

The core workflow challenge is:
- Detecting unsafe speed or erratic lateral movement early
- Notifying the driver immediately via hands-free alerts
- Verifying whether the driver self-corrects downstream
- Escalating unresolved or severe cases to a human officer rather than blind automation
- Maintaining a verifiable, tamper-evident log of every enforcement decision

---

## 3-Node Enforcement Model

1. **Node 1 — Detection & Real-Time Alert**
   - Detects speed violations or severe lateral weaving (`SDLP`) and dispatches an immediate driver notification (voice TTS + notice preview).
2. **Node 2 — Automated Compliance Check (500 m Urban / 1 km Highway)**
   - Gives the driver a defined corridor window to decelerate.
   - If compliant at Node 2, the case closes automatically with **₹0 fine**.
3. **Node 3 — Human Officer Review & HSIP Gate**
   - Unrectified or high-risk cases pause for human officer confirmation:
     - **Level 2:** Confirmed e-Challan + demerit points.
     - **Level 3 (HSIP):** Controlled signal preemption to red + patrol dispatch.
     - **Dismiss:** Clears false positives.

---

## Engineering & Physics Basis

- **IRC:35 Perspective Homography:** Calibrates pixel-to-meter projection using standard 3.0 m lane dashes and 4.5 m gaps (7.5 m cycle) to compute ground-plane speed ($v = \Delta d / \Delta t$) and Standard Deviation of Lateral Position ($SDLP \ge 0.45\text{ m}$).
- **IRC:73 Weather-Adaptive Stopping Sight Distance ($SSD$):**
  $$SSD = 0.278 \cdot v \cdot t_r + \frac{v^2}{254(f \pm 0.01S)}$$
  Dynamically scales the enforced speed threshold from **60 km/h** on dry asphalt ($f = 0.35$) to **42 km/h** on wet pavement ($f = 0.18$).
- **Surrogate Safety Measures (SSMs):** Evaluates Time-to-Collision ($TTC$) and Deceleration Rate to Avoid Crash ($DRAC$) for pre-collision conflict assessment.
- **BSA 2023 Section 63 Evidence Hashing:** Seals canonical violation telemetry with a 64-character **SHA-256** digest for tamper verification.

---

## Project Structure

```text
RTVN-HSIP-Preemptive-Traffic-AI/
├── index.html                        # Command center & 3-node corridor dashboard
├── notification-preview.html         # Driver-side real-time notification preview
├── styles.css                        # Dashboard styling
├── js/                               # Modular front-end simulation engine
│   ├── app.js                        # Main controller & event loop
│   ├── config.js                     # Corridor & physics constants
│   ├── state.js                      # Centralized runtime state
│   ├── rules.js                      # Thresholds & escalation rules
│   ├── scenarios.js                  # Pre-built corridor test scenarios
│   ├── render.js                     # UI & telemetry rendering
│   └── notification-preview.js       # Receiver sync & Web Speech TTS
├── rtvn_hsip_cv_engine.py            # Python IRC:35/IRC:73 physics, CV & SHA-256 engine
├── ├── sample_data/
│   ├── traffic_cases.json            # Sample scenarios for the web dashboard
│   └── corridor_telemetry_logs.json  # Verified Python engine output & SHA-256 logs
├── requirements.txt                  # Python dependencies
├── LICENSE.txt                       # MIT License
├── .gitignore
└── README.md
