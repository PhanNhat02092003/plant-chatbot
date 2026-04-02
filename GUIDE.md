# API Usage Guide

Base URL: `http://localhost:9696`  
Interactive docs: `http://localhost:9696/docs`

---

## Endpoints Overview

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/api/classify` | Classify one or more plant images |
| `POST` | `/api/qa` | Ask a question about plants (RAG + Gemini) |
| `GET`  | `/api/plants` | Get all plant metadata |
| `GET`  | `/api/plant-images/{scientific_name}` | Get image list for a species |
| `POST` | `/api/reset-conversation` | Clear session conversation history |
| `GET`  | `/api/session-stats` | Active session count and timeout info |

---

## 1. `POST /api/classify` — Classify plant image(s)

Accepts one or more images as `multipart/form-data`. Returns top-6 species predictions.

**Request**
```
Content-Type: multipart/form-data
Field: files  (one or more image files)
```

**curl — single image**
```bash
curl -X POST http://localhost:9696/api/classify \
  -F "files=@plant.jpg"
```

**curl — multiple images**
```bash
curl -X POST http://localhost:9696/api/classify \
  -F "files=@img1.jpg" \
  -F "files=@img2.jpg"
```

**Python**
```python
import requests

with open("plant.jpg", "rb") as f:
    response = requests.post(
        "http://localhost:9696/api/classify",
        files=[("files", ("plant.jpg", f, "image/jpeg"))]
    )

data = response.json()
for r in data["results"]:
    print(f"{r['label']:<40} {r['confidence']:.2%}")
```

**Response**
```json
{
  "results": [
    {"label": "Zingiber officinale",     "confidence": 0.823, "image_path": "/plant-images/Zingiber officinale/001.jpg"},
    {"label": "Zingiber zerumbet",       "confidence": 0.091, "image_path": null},
    {"label": "Curcuma longa",           "confidence": 0.043, "image_path": null},
    {"label": "Curcuma zedoaria",        "confidence": 0.021, "image_path": null},
    {"label": "Alpinia officinarum",     "confidence": 0.013, "image_path": null},
    {"label": "Kaempferia galanga",      "confidence": 0.009, "image_path": null}
  ]
}
```

**Out-of-distribution image** (not a known plant)
```json
{
  "results": [
    {"label": "Không tồn tại trong cơ sở dữ liệu", "confidence": 0.95, "image_path": null}
  ]
}
```

> **Note:** `image_path` on the top result is a relative URL to the species' representative image. Prefix with the base URL to display it: `http://localhost:9696/plant-images/Zingiber officinale/001.jpg`

---

## 2. `POST /api/qa` — Ask a question

Accepts JSON. Supports multi-turn conversation via `session_id`, and cross-modal retrieval via `visual_priors`.

**Request body**
```json
{
  "question":      "string  (required)",
  "label":         "string  (optional) — top species from /api/classify",
  "session_id":    "string  (optional) — omit to start a new session",
  "visual_priors": "object  (optional) — {scientific_name: confidence}"
}
```

**Response body**
```json
{
  "answer":              "string",
  "session_id":          "string",
  "species_text_scores": {"Zingiber officinale": 0.142, "...": 0.031}
}
```

---

### 2a. Text-only question

```bash
curl -X POST http://localhost:9696/api/qa \
  -H "Content-Type: application/json" \
  -d '{
    "question": "Cây gừng có tác dụng chữa bệnh gì?"
  }'
```

```python
import requests

resp = requests.post("http://localhost:9696/api/qa", json={
    "question": "Cây gừng có tác dụng chữa bệnh gì?"
})
print(resp.json()["answer"])
```

---

### 2b. Question with species label

Pass the top `label` from `/api/classify` to anchor the answer to a specific plant.

```python
resp = requests.post("http://localhost:9696/api/qa", json={
    "question": "Liều dùng và cách chế biến như thế nào?",
    "label":    "Zingiber officinale"
})
```

---

### 2c. Multi-turn conversation (session)

Save the `session_id` from the first response and reuse it. The system remembers up to 10 turns.

```python
import requests, uuid

BASE = "http://localhost:9696"
session_id = str(uuid.uuid4())   # or keep None to let server assign one

# Turn 1
r1 = requests.post(f"{BASE}/api/qa", json={
    "question":   "Cây lô hội chữa được bệnh gì?",
    "session_id": session_id
})
session_id = r1.json()["session_id"]   # save server-assigned ID
print(r1.json()["answer"])

# Turn 2 — follow-up, no need to repeat the plant name
r2 = requests.post(f"{BASE}/api/qa", json={
    "question":   "Liều dùng cụ thể là bao nhiêu?",
    "session_id": session_id
})
print(r2.json()["answer"])

# Turn 3
r3 = requests.post(f"{BASE}/api/qa", json={
    "question":   "Có tác dụng phụ nào không?",
    "session_id": session_id
})
print(r3.json()["answer"])
```

---

### 2d. Full workflow: classify image → ask question (HVDE enabled)

Pass `visual_priors` from `/api/classify` to activate **HVDE** — the image predictions are fused into the BGE-M3 query embedding, improving retrieval for visually-identified plants.

```python
import requests

BASE = "http://localhost:9696"

# Step 1 — Classify
with open("ginger.jpg", "rb") as f:
    classify_resp = requests.post(
        f"{BASE}/api/classify",
        files=[("files", ("ginger.jpg", f, "image/jpeg"))]
    ).json()

results = classify_resp["results"]
top_label = results[0]["label"]

# Build visual_priors dict from all predictions
visual_priors = {
    r["label"]: r["confidence"]
    for r in results
    if r["label"] != "Không tồn tại trong cơ sở dữ liệu"
}

print(f"Identified: {top_label}")
print(f"Visual priors: {visual_priors}")

# Step 2 — Ask with HVDE
qa_resp = requests.post(f"{BASE}/api/qa", json={
    "question":      "Cây này dùng để chữa bệnh gì và liều dùng như thế nào?",
    "label":         top_label,
    "visual_priors": visual_priors
}).json()

print("\nAnswer:")
print(qa_resp["answer"])
print("\nSession ID:", qa_resp["session_id"])
print("Species scores:", qa_resp["species_text_scores"])
```

---

## 3. `GET /api/plants` — All plant metadata

Returns the full botanical metadata for every species in the database.

```bash
curl http://localhost:9696/api/plants
```

```python
plants = requests.get("http://localhost:9696/api/plants").json()
# dict keyed by scientific name
print(list(plants.keys())[:5])
print(plants["Zingiber officinale"])
```

**Response shape (per species)**
```json
{
  "Zingiber officinale": {
    "Ten khoa hoc": "Zingiber officinale",
    "Ten tieng Viet": "Gung",
    "Mo ta": "...",
    "Sinh hoc & Sinh thai": "...",
    "Phan bo": "...",
    "Ten ho khoa hoc": "Zingiberaceae"
  }
}
```

---

## 4. `GET /api/plant-images/{scientific_name}` — Images for a species

```bash
curl "http://localhost:9696/api/plant-images/Zingiber%20officinale"
```

```python
import urllib.parse

name = "Zingiber officinale"
resp = requests.get(
    f"http://localhost:9696/api/plant-images/{urllib.parse.quote(name)}"
).json()

for img in resp["images"]:
    print(f"http://localhost:9696{img['path']}")
```

**Response**
```json
{
  "plant": "Zingiber officinale",
  "total_images": 12,
  "images": [
    {"filename": "001.jpg", "path": "/plant-images/Zingiber officinale/001.jpg", "is_primary": true,  "order": 0},
    {"filename": "002.jpg", "path": "/plant-images/Zingiber officinale/002.jpg", "is_primary": false, "order": 1}
  ]
}
```

---

## 5. `POST /api/reset-conversation` — Clear session history

```bash
curl -X POST http://localhost:9696/api/reset-conversation \
  -H "Content-Type: application/json" \
  -d '{"session_id": "your-session-id"}'
```

```python
requests.post("http://localhost:9696/api/reset-conversation", json={
    "session_id": session_id
})
```

---

## 6. `GET /api/session-stats` — Session information

```bash
curl http://localhost:9696/api/session-stats
```

```json
{
  "active_sessions": 3,
  "session_timeout_minutes": 30
}
```

---

## End-to-end Python example

```python
"""
Complete example: image classification + multi-turn Q&A with HVDE.
"""
import requests, uuid

BASE = "http://localhost:9696"
IMAGE_PATH = "plant.jpg"

# ── 1. Classify ──────────────────────────────────────────────────────────────
with open(IMAGE_PATH, "rb") as f:
    classify = requests.post(
        f"{BASE}/api/classify",
        files=[("files", (IMAGE_PATH, f, "image/jpeg"))]
    ).json()

results = classify["results"]
top = results[0]

if top["label"] == "Không tồn tại trong cơ sở dữ liệu":
    print("Image not recognized as a known plant.")
    exit()

top_label    = top["label"]
visual_priors = {r["label"]: r["confidence"] for r in results
                 if r["label"] != "Không tồn tại trong cơ sở dữ liệu"}

print(f"Plant identified: {top_label} ({top['confidence']:.1%})")

# ── 2. Start Q&A session ─────────────────────────────────────────────────────
session_id = None

questions = [
    "Cây này có tác dụng chữa bệnh gì?",
    "Cách chế biến và liều dùng cụ thể là bao nhiêu?",
    "Có lưu ý hay tác dụng phụ nào cần biết không?",
]

for i, question in enumerate(questions, 1):
    payload = {
        "question":   question,
        "label":      top_label,
        "session_id": session_id,
    }
    # Pass visual_priors only on first turn to enable HVDE
    if i == 1:
        payload["visual_priors"] = visual_priors

    resp = requests.post(f"{BASE}/api/qa", json=payload).json()
    session_id = resp["session_id"]   # persist for next turn

    print(f"\n[Turn {i}] {question}")
    print(resp["answer"])

# ── 3. Reset when done ───────────────────────────────────────────────────────
requests.post(f"{BASE}/api/reset-conversation", json={"session_id": session_id})
print("\nSession cleared.")
```

---

## Error reference

| HTTP Status | Meaning |
|-------------|---------|
| `400` | Missing required field (`question`, `files`) |
| `500` | Model not loaded, or inference error — check server logs |

All errors return:
```json
{"detail": "Error description"}
```
