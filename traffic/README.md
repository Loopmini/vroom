# Traffic-aware matrices for Iceland

`matrix_builder.py` turns a VROOM problem with coordinates into one with custom
matrices that reflect live traffic and road conditions:

- travel times and distances from TomTom (Orbis Routing, live traffic)
- road conditions from Vegagerðin's DATEX II service: time on slippery or snowy
  sections is multiplied by a factor, and a route along a closed section is
  given a prohibitive duration

```
python3 traffic/matrix_builder.py problem.json > problem_with_matrices.json
bin/vroom -i problem_with_matrices.json
```

Set `TOMTOM_API_KEY` unless a proxy adds the `TomTom-Api-Key` header. No Python
packages are needed. Tests: `cd traffic && python3 -m unittest`.

## Limits

- One TomTom request per ordered pair of locations, so n locations cost
  n·(n−1) requests. Fine for tens of stops, not for hundreds.
- The matrix is a snapshot for departure now. Rebuild it to follow traffic.
- The factors in `SLOWDOWN` are first guesses and need tuning.
- Pairs with no open road get a duration of 7 days and are listed on stderr.
  Give vehicles a `time_window` so VROOM leaves such jobs unassigned.
- Axle weight limits and point incidents (roadworks etc.) are not used yet.
