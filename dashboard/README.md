# Sentinel dashboard

Vite + React + TypeScript + recharts. Builds to `dashboard/dist`, which the API serves at `/`.

```bash
cd dashboard
npm ci
npm run dev      # http://localhost:5173, proxies /api to http://127.0.0.1:8000 (override with SENTINEL_API=...)
npm run build    # -> dist/
npm test         # vitest unit tests (normalisation, mock engine, chart/topology helpers)
```

Data layer (`src/api/client.ts`): every call goes to the real API first. If the API is unreachable (network error,
5xx, or a static host answering `/api/*` with HTML) it transparently switches to `src/api/mock.ts`, an in-browser
simulation of the whole loop (chaos -> anomaly -> incident -> RCA -> approval -> execution -> verification -> KB).
The header shows "Live API" or "Demo data". Force the simulation with `?mock=1`. Payloads pass through
`src/api/normalize.ts`, which accepts the store's JSON columns (`services_json`, `rca_json`, ...) and aliases.

Pages (hash routes): `#/overview` (KPIs, topology with impacted path, health grid, predictions, cost hints, live
charts, chaos), `#/incidents/:id` (RCA with evidence + confidence, correlated alerts, actions with risk badges and
approve/reject, verification, timeline, recovery report download), `#/chaos`, `#/kb`, `#/ask` (ops chat).
