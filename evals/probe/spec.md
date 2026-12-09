---
title: Add clamp(x, lo, hi)
allowed_paths:
  - calc.py
  - test_calc.py
acceptance:
  - python3 -c "from calc import clamp; assert clamp(5, 0, 3) == 3 and clamp(-1, 0, 3) == 0 and clamp(2, 0, 3) == 2"
---

## Goal
Add `clamp(x, lo, hi)` to calc.py: returns lo if x < lo, hi if x > hi, else x. Add unittest cases in test_calc.py.

## Input domain
x, lo, hi are ints or floats with lo <= hi.

## Out of scope
lo > hi, NaN, non-numeric types.

## Acceptance
- `make verify` passes and covers below, inside and above the range, and both bounds exactly.
