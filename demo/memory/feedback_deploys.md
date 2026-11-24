---
name: feedback-deploys
description: Lessons from deploying the shop.
metadata:
  type: feedback
---

Fly's remote builder times out on large images; build locally with `--local-only`.
**Why:** two failed deploys in October.
**How to apply:** any deploy of `crumb-api` uses `fly deploy --local-only`.
