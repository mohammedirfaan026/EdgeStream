# Phase 6: Real Playback Data Collection

Use this checklist before training the buffering-risk model. The goal is to
collect reproducible LAN telemetry, not to create favourable scores.

## Before each run

1. Start the origin server on Laptop A, edge Nginx on Laptop B, and the AI
   monitoring server on Laptop C.
2. Open the player through Laptop B (`http://<EDGE_IP>/static/viewer/`) and
   confirm the dashboard on Laptop C receives a session and predictions.
3. Note the video ID, device used for viewing, condition, and start time in a
   lab notebook. Do not reuse the synthetic-data generator for this phase.
4. On the viewer laptop, apply the selected condition from
   [network_tests/throttle_guide.md](network_tests/throttle_guide.md).

## Minimum collection plan

Run the same video under each condition for five minutes per session:

| Sessions | Condition | Target |
|---:|---|---|
| 5 | Normal LAN | Stable playback reference |
| 5 | 2 Mbps limit | Quality switches and occasional stalls |
| 5 | 1 Mbps limit | Buffering events |
| 3 | Variable 0.5–5 Mbps | Changing network behaviour |

The target is at least 20 real buffering labels and 1,000 telemetry rows. If
the throttled sessions do not buffer, use a higher rendition or lower the
bandwidth limit; record the adjustment.

## After collection

Run these commands on Laptop C:

```powershell
cd D:\Edgestream\ai-monitoring-server
python scripts\export_data.py
python scripts\train.py
python ..\experiments\ai_evaluation\evaluate.py
```

`train.py` rejects synthetic `synth-` sessions and insufficient positive
examples. This is intentional. Only copy measured results into
`experiments/ai_evaluation/results.md` after the commands complete with real
data. Record the commands' output, LAN settings, date, and limitations.
