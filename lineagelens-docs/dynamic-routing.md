# Dynamic Model Routing

The proxy classifies requests (`simple` / `standard` / `complex` in `lineagelens-proxy/classifier.py`) and can route simple prompts to a cheaper configured model per workspace policy (`/policies/routing`).
Both the requested model (`originalModel`) and routed model (`routedModel`) plus estimated savings are stored in `ProvenanceRecord.routing_decision`.
Configure via Dashboard → **Admin → Policies** or `POST /policies/routing`, and verify with `GET /policies/routing/internal` (authenticated by `PROXY_STATIC_TOKEN`).
