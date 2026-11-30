# xtm-one #3138 retest evidence: rejudge cut joins against the MP4

- Run 2cda9af6-1b1a-44a5-9440-1ea2852948a0, item 59b68971
- Video b487288e-5597-4ebd-a554-58198f6aa483, revision 211 (not saved, not rendered in this run)
- Render 8ab4f894-3785-47cc-b186-dbfd4759f2f9, high, 1920x1080, 60 fps, MP4 file 9e626f9d-8661-44ad-865a-49fe39f5db32, 13,168 frames, 219.47 s of video stream (container 219.517 s); revision plan 218.2 s (rejudge note)
- Rejudge: get_video_jobs(render_ids=[8ab4f894], rejudge=true), checked_at 2026-11-30T06:58:09Z, build 1.261130.0-dev.e37684d, quality report v63, current true, "nothing drawn", 84.4 s
- Rejudge note: "The revision plans 218.2 s and the MP4 plays 219.5 s: 10 of 11 cut(s) read on the MP4's frames at 60 fps and the scene times moved onto them (largest move 1.33 s); 1 placed between the cuts read, no change standing out near them."

## Method of the measurement
PyAV decode of the MP4 in the sandbox, frames 0 to 12,482 (0 to 208.05 s; every join of the table is before 166.3 s). Per frame a 160x90 grey thumbnail, mean absolute difference between consecutive frames. Measured cut = the frame whose picture is new at the largest difference within 2.5 s either side of the table join. Blend weight = least-squares weight of the previous frame in (previous, next). The join that disagreed was read again at 960x540 grey and by eye at 1920x1080.

## Cuts table of the answer against the measured cuts (60 fps frame numbers)

| Join | Table frame | Table s | Measured cut frame | Measured s | Gap (frames) | Diff at measured cut | Weight of previous frame at cut-1 / cut | Caption start minus table s |
|---|---|---|---|---|---|---|---|---|
| s10-xtmone > s10-xtmone-b | 4656 | 77.600 | 4656 | 77.600 | 0 | 8.19 | 0.996 / 0.000 | 0.350 |
| s07-opencti > s07-opencti-b | 5439 | 90.650 | 5439 | 90.650 | 0 | 10.00 | 0.997 / 0.000 | 0.350 |
| s07-opencti-b > s07-opencti-c | 5714 | 95.233 | 5714 | 95.233 | 0 | 9.64 | 1.001 / 0.000 | 0.334 |
| s07-opencti-c > s07-opencti-d | 5987 | 99.783 | 5987 | 99.783 | 0 | 9.48 | 0.999 / 0.000 | 0.334 |
| s07-opencti-d > s07-opencti-e | 6495 | 108.250 | 6495 | 108.250 | 0 | 11.37 | 0.999 / 0.000 | 0.350 |
| s09-openaev > s09-openaev-b | 7631 | 127.183 | 7631 | 127.183 | 0 | 10.69 | 0.999 / 0.000 | 0.334 |
| **s09-openaev-b > s09-openaev-c** | **7927** | **132.117** | **7904** | **131.733** | **23 (0.383 s late)** | 4.27 (0.10 at the table join) | 1.001 / 0.000 | **-0.034** |
| s09-openaev-c > s09-openaev-d | 8178 | 136.300 | 8178 | 136.300 | 0 | 9.83 | 0.998 / 0.000 | 0.350 |
| s09-openaev-d > s09-openaev-e | 8414 | 140.233 | 8414 | 140.233 | 0 | 8.12 | 0.999 / 0.000 | 0.334 |
| s11-opencrq-a > s11-opencrq-b | 9704 | 161.733 | 9704 | 161.733 | 0 | 12.54 | 1.000 / 0.000 | 0.350 |
| s11-opencrq-b > s11-opencrq-c | 9978 | 166.300 | 9978 | 166.300 | 0 | 14.70 | 1.001 / 0.000 | 0.350 |

Ten joins sit on the real cut to the frame, each a clean cut (no mixed frame either side). The captions file agrees: every narration starts 0.33 to 0.35 s after its cut; for s09-openaev-c the caption starts at 132.083 s, which is 0.350 s after the measured cut at 131.733 s and 0.034 s BEFORE the table join.

## The join that fails: s09-openaev-b > s09-openaev-c
Read at 960x540 grey, mean absolute difference frame k-1 to k:
- 7903: 0.404, **7904: 5.299**, 7905: 0.010, 7906 to 7924: 0.001 to 0.013, 7925: 0.024, 7926: 0.110, 7927: 0.113, 7928: 0.124, 7929: 0.114
- weight of the previous frame: 7903 0.998, 7904 0.000 (clean cut, no mixed frame)
- frame 7926 against 7903 (scene b): 5.437; against 7904 (scene c): 0.170. Frame 7926 is scene c.
- weight of the previous frame at 7926, 7927, 7928, 7929: 0.496, 0.517, 0.496, 0.499, residual 0.02: every frame of a linear caption fade is the half mix of its neighbours.

By eye at 1920x1080 (files below): 7903 is the Findings list, 7904 the Scenarios list; 7924 to 7929 all show the Scenarios list, and the only thing that changes from 7926 is the caption pill fading in.

The rejudge's finding on this join: double_image, warn, at 132.1 s, frame 7926, scene_id s09-openaev-b, "the frame at the cut from s09-openaev-b to s09-openaev-c draws two pictures at once ... a 51% mix of the two scenes", data.join "cut", blend 0.507. Frame 7926 is one picture, of scene s09-openaev-c, 22 frames after the real cut.

## data.frame rate of the answer
Every finding's data.frame equals its "at" times 60: 1797 (29.952 s), 4229 (70.487), 4554 (75.9), 4656 (77.6), 5714 (95.233), 5987 (99.783), 7926 (132.1), 9586 (159.767). The cuts block says fps 60.0. The "frames" block of the picture check says fps 30.0, 6584 frames (its own sampling count, no frame number of a finding is counted on it).

## Frame proofs
- sheet_7904_7927.png (file aa359bac-86ab-46f1-a7f7-aec6c3dde128): frames 7902 to 7905 and 7924 to 7929
- f7926.png (file 0c4541cf-5ef5-487e-98fb-72f33d4236a9): the flagged frame at 1920x1080
- diff_7925_7927_x20.png (file 49ad7be7-8c2d-42dc-b590-4c7ff783792e): only the caption pill differs
- diff_7903_7904_x4.png (file 3db2a0d1-6071-472a-994d-765600fbefde): the whole page changes at the real cut
