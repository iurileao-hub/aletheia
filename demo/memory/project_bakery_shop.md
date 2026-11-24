---
name: project-bakery-shop
description: Online pre-orders for Mara's bakery (Django app).
metadata:
  type: project
  status: active
  repo: crumb
---

# Bakery shop

## Where things run
- The shop API runs on Fly as `crumb-api` in `gru`, scaled to zero (0 machines started).
- Staging is the Fly app `crumb-staging`.
- Database: Supabase project `crumb-prod`, active, in sa-east-1.
- Code lives in `mara-bakes/crumb` (private: it has the supplier price list).

## Decisions
- D1: pre-orders close at 20:00 the day before.
- D2: pay at pickup; no card data ever touches the app.
