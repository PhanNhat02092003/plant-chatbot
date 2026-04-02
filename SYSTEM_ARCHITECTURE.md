# System Architecture

## 1. Overall System

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                           CLIENT (React 18 / SPA)                           │
│                                                                             │
│   ┌──────────────┐   ┌──────────────────┐   ┌───────────┐   ┌──────────┐    │
│   │ LandingPage  │   │  PlantChatbot    │   │  Library  │   │  Gallery │    │
│   │      /       │   │    /chatbot      │   │ /library  │   │ /gallery │    │
│   └──────────────┘   └────────┬─────────┘   └───────────┘   └──────────┘    │
│                               │                                             │
│         useApi.js (axios) ◄───┘    cacheService.js (IndexedDB cache)        │
│         imageUtils.js (client-side image compression before upload)         │
└───────────────────────────────┬─────────────────────────────────────────────┘
                                │ HTTP  (port 3000 → 9696)
┌───────────────────────────────▼─────────────────────────────────────────────┐
│                        BACKEND  (FastAPI / Uvicorn)                         │
│                             app/main.py                                     │
│                                                                             │
│   POST /api/classify ──► Classification Pipeline                            │
│   POST /api/qa       ──► Q&A Pipeline                                       │
│   GET  /api/plants   ──► Plant Metadata (JSON / MongoDB)                    │
└───────────────────────────────┬─────────────────────────────────────────────┘
                                │
          ┌─────────────────────┴─────────────────────┐
          │                                           │
          ▼                                           ▼
┌─────────────────────┐                   ┌──────────────────────┐
│ Classification      │                   │  Q&A Pipeline        │
│ Pipeline            │                   │  plant_nlp_system.py │
│                     │                   │                      │
│ 1. OOD Detection    │                   │ SessionManager       │
│    (FAISS L2 +      │  visual_priors    │  ├─ per-session      │
│     class-avg dist) │ ────────────────► │  │  conv. history    │
│                     │                   │  └─ max 10 turns     │
│ 2. HybridClassifier │                   │                      │
│    ConvNeXt V2 +    │                   │ QuestionClassifier   │
│    ViT fusion       │                   │  ├─ medical          │
│    → Top-K species  │                   │  └─ botanical/general│
│      + confidences  │                   │         │            │
└─────────────────────┘                   │         ▼            │
                                          │   HVDE-GraphRAG      │
                                          │   (full_rag_system)  │
                                          └──────────────────────┘
```

---

## 2. Classification Pipeline

```
 Query Image
      │
      ▼
┌─────────────────────────────────────┐
│         OOD Detection               │
│  ImageRetrievalSystem               │
│  (retrieval_system.py)              │
│                                     │
│  FAISS IndexFlatL2 (image features) │
│  • Retrieve k=100 nearest neighbors │
│  • Expand until ≥10 unique classes  │
│  • Compute per-class avg L2 dist    │
│  • min_avg_dist > threshold → OOD   │
└──────────────┬──────────────────────┘
               │ In-distribution
               ▼
┌─────────────────────────────────────┐
│        HybridClassifier             │
│  (classifier.py / simImage.py)      │
│                                     │
│  ┌─────────────┐  ┌──────────────┐  │
│  │  ConvNeXt V2│  │     ViT      │  │
│  │  (spatial   │  │  (global     │  │
│  │   features) │  │   context)   │  │
│  └──────┬──────┘  └──────┬───────┘  │
│         │ Feature Fusion │          │
│         └───────┬────────┘          │
│           ┌─────▼──────┐            │
│           │  Projector │            │
│           └─────┬──────┘            │
│                 │ embedding         │
│           Softmax → Top-K           │
│           {species: confidence}     │
└─────────────────────────────────────┘
               │
               ▼
     visual_priors dict
  {scientific_name → confidence}
  forwarded to Q&A pipeline
```

---

## 3. RAG Pipeline — HVDE-GraphRAG (Detail)

The core novelty for the paper. A 10-step retrieval pipeline in `full_rag_system.py`.

### 3.1 Index Structure (built offline)

```
plant_graph.json  +  merge_metadata.json
          │
          ▼
   build_embeddings()
          │
    ┌─────┴──────────────────────────────────────────────────────┐
    │  For each plant species:                                   │
    │    ① botanical chunk  — description, ecology, distribution │
    │    ② medical chunk    — conditions treated, dosage, prep   │
    └───────────────────────────┬────────────────────────────────┘
                                │  BGE-M3 (BAAI/bge-m3)
                                │  encode()  → float32 (1024-d)
                                ▼
                   faiss.normalize_L2(embeddings)
                                │
              ┌─────────────────┼──────────────────────┐
              ▼                 ▼                      ▼
    ┌──────────────────┐  ┌─────────────┐   ┌──────────────────────┐
    │ FAISS Index      │  │  BM25Okapi  │   │ Per-species mean     │
    │ (IndexFlatIP or  │  │ (underthesea│   │ embeddings           │
    │  IVF / IVF-PQ)   │  │   tokenizer)│   │ species_embeddings   │
    │ faiss_index.index│  │ bm25_model  │   │ [HVDE artifact]      │
    └──────────────────┘  └─────────────┘   └──────────────────────┘
              │                                         │
              ▼                                         ▼
    chunk_embeddings.npy              species_chunks_map.pkl
    [SEG-PPR artifact]                [GGEE artifact]
    normalized (N × 1024)
```

---

### 3.2 Query-Time: 10-Step Retrieval Pipeline

```
    User Question (Vietnamese text)
    +  visual_priors {species: confidence}   ← from classifier (optional)
              │
              ▼
 ┌────────────────────────────────────────────────────────────────────┐
 │  STEP 1 ── ATR: Adaptive Type-Routed Intent Classification         │
 │                                                                    │
 │  Keyword matching against medical / botanical vocabulary           │
 │  → intent ∈ { 'medical', 'botanical', 'general' }                  │
 └──────────────────────────────────┬─────────────────────────────────┘
                                    │
                                    ▼
 ┌────────────────────────────────────────────────────────────────────┐
 │  STEP 2 ── HVDE: Hypothetical Visual Document Embedding            │
 │                                                                    │
 │  q_text  = BGE-M3.encode(question)   → unit vector (1024-d)        │
 │                                                                    │
 │  IF visual_priors provided:                                        │
 │    HVDE  = Σ  p(s) · species_embedding[s]   (weighted mean)        │
 │            s                                                       │
 │    HVDE  = normalize(HVDE)                                         │
 │                                                                    │
 │    Entropy gate:                                                   │
 │      H(p)  = −Σ p(s) log p(s)                                      │
 │      β     = 1 − H(p) / log K    ∈ [β_min, β_max]                  │
 │                      (β_min=0.05, β_max=0.85)                      │
 │                                                                    │
 │    q_final = normalize( (1−β)·q_text + β·HVDE )                    │
 │                                                                    │
 │  ELSE:  q_final = q_text,  β = 0                                   │
 └──────────────────────────────────┬─────────────────────────────────┘
                       ┌────────────┘
           ┌───────────▼──────────────┐
           │                          │
           ▼                          ▼
 ┌──────────────────────┐   ┌─────────────────────────┐
 │  STEP 3              │   │  STEP 4                 │
 │  Dense Search        │   │  Sparse Search (BM25)   │
 │  (FAISS)             │   │  (underthesea tokenizer)│
 │                      │   │                         │
 │  query: q_final      │   │  query: raw text tokens │
 │  → top candidate_k   │   │  BM25Okapi.get_scores() │
 │    (doc_idx, sim)    │   │  → top candidate_k      │
 │                      │   │    (doc_idx, bm25_score)│
 └──────────┬───────────┘   └──────────────┬──────────┘
            │                              │
            ▼                              ▼
 ┌──────────────────────────────────────────────────────────────────┐
 │  STEP 5 ── ATR Chunk-Type Boosting                               │
 │                                                                  │
 │  IF intent == 'medical':                                         │
 │    score ×= CHUNK_TYPE_BOOST (1.5) for medical chunks            │
 │  IF intent == 'botanical':                                       │
 │    score ×= CHUNK_TYPE_BOOST (1.5) for botanical chunks          │
 │  Re-sort both ranked lists by boosted score                      │
 └──────────────────────────────────┬───────────────────────────────┘
                                    │
                                    ▼
 ┌────────────────────────────────────────────────────────────────────┐
 │  STEP 6 ── IDF-Entropy Adaptive Alpha                              │
 │                                                                    │
 │  mean_IDF = mean( IDF(token) for token in query_tokens )           │
 │  α = 0.2 + 0.6 × mean_IDF / (mean_IDF + IDF_CALIBRATION)           │
 │                              (IDF_CALIBRATION = 3.0)               │
 │  α ∈ [0.2, 0.8]                                                    │
 │   → high-IDF (rare terms): α → 0.8  (trust BM25 more)              │
 │   → low-IDF (semantic):    α → 0.2  (trust FAISS more)             │
 └──────────────────────────────────┬─────────────────────────────────┘
                                    │
                                    ▼
 ┌────────────────────────────────────────────────────────────────────┐
 │  STEP 7 ── AW-RRF: Adaptive Weighted Reciprocal Rank Fusion        │
 │                                                                    │
 │  score(d) = (1−α) · 1/(k + rank_dense(d))                          │
 │           +    α  · 1/(k + rank_sparse(d))                         │
 │                          (k = RRF_K = 60)                          │
 │                                                                    │
 │  → Unified ranked list: [(doc_idx, fused_score), ...]              │
 └──────────────────────────────────┬─────────────────────────────────┘
                                    │
                                    ▼
 ┌────────────────────────────────────────────────────────────────────┐
 │  STEP 8 ── GGEE: Graph-Guided Evidence Expansion                   │
 │                                                                    │
 │  Top-3 retrieved species identified by aggregated AW-RRF score     │
 │                                                                    │
 │  FOR each top species:                                             │
 │    medical intent  → co-treatment partners (shared conditions)     │
 │    botanical intent→ same-family plants                            │
 │    general intent  → union of both                                 │
 │                                                                    │
 │  Inject neighbor chunks not already in results:                    │
 │    injected_score = max_score × GRAPH_EXPANSION_DISCOUNT (0.65)    │
 │    limited to GRAPH_EXPANSION_K (2) neighbors per species          │
 │                                                                    │
 │  → Expanded ranked list                                            │
 └──────────────────────────────────┬─────────────────────────────────┘
                                    │
                                    ▼
 ┌────────────────────────────────────────────────────────────────────┐
 │  STEP 9 ── SEG-PPR: Semantic Evidence Graph + Personalized         │
 │            PageRank  (core novel contribution)                     │
 │                                                                    │
 │  Insight: all prior steps score chunks independently.              │
 │  SEG-PPR captures collective evidence coherence:                   │
 │  mutually-reinforcing chunks rise; isolated outliers fall.         │
 │                                                                    │
 │  ① Build candidate embedding matrix E ∈ ℝ^{n × d}                  │
 │    E[i] = chunk_embeddings[doc_idx_i]    (pre-stored, unit-norm)   │
 │                                                                    │
 │  ② Full pairwise cosine similarity:                                │
 │    S = E · Eᵀ   ∈ ℝ^{n × n}                                        │
 │    S[i,i] = 0   (no self-loops)                                    │
 │                                                                    │
 │  ③ Sparsify (kNN, k = SEG_K_NEIGHBORS = 5):                        │
 │    Zero entries below the k-th largest per row                     │
 │    Clip negatives to 0 → shift to non-negative similarities        │
 │                                                                    │
 │  ④ Row-normalise → Ã (row-stochastic adjacency):                   │
 │    Ã[i,j] = S[i,j] / Σ_j S[i,j]                                    │
 │                                                                    │
 │  ⑤ Teleport distribution q (normalised AW-RRF scores):             │
 │    q[i] = score[i] / Σ score   (probability distribution)          │
 │                                                                    │
 │  ⑥ Personalized PageRank (power iteration):                        │
 │    r⁽⁰⁾ = q                                                        │
 │    r⁽ᵗ⁺¹⁾ = (1−d)·q + d·Ãᵀ·r⁽ᵗ⁾    until ‖r⁽ᵗ⁺¹⁾−r⁽ᵗ⁾‖₁ < ε        │
 │               d = SEG_DAMPING = 0.85                               │
 │               ε = SEG_CONVERGENCE_TOL = 1e-6                       │
 │               max T = SEG_MAX_ITER = 30                            │
 │                                                                    │
 │  ⑦ Re-rank candidates by r* (PPR stationary scores)                │
 │                                                                    │
 │  → PPR-reranked list: [(doc_idx, ppr_score), ...]                  │
 └──────────────────────────────────┬─────────────────────────────────┘
                                    │
                                    ▼
 ┌────────────────────────────────────────────────────────────────────┐
 │  STEP 10 ── T→I Species Text Scores  (payload for image reranking) │
 │                                                                    │
 │  species_text_scores[s] = Σ  ppr_score(chunk)                      │
 │                            chunk ∈ species s                       │
 └──────────────────────────────────┬─────────────────────────────────┘
                                    │
                        ┌───────────┴──────────────┐
                        ▼                          ▼
              Top-K chunks selected        species_text_scores
              → build_context_for_         forwarded to image
                generation()              retrieval (T→I)
                        │
                        ▼
              Gemini LLM (gemini-2.5-flash)
              + conversation history (max 10 turns)
                        │
                        ▼
                  Final Answer (Vietnamese)
```

---

## 4. Image Retrieval — SEG-PPR (T→I Fusion + Graph Reranking)

```
    Query Image   +   species_text_scores {s: score}
          │                      │
          ▼                      ▼
 extract_features()       normalise to [0,1]
 ConvNeXt+ViT → L2-norm   max_text = max(scores)
          │
          ▼
 FAISS IndexFlatL2.search(query_feat, candidate_k=top_k×6)
 → (L2 distances, indices)
          │
          ▼
 ┌──────────────────────────────────────────┐
 │  T→I Combined Scoring                    │
 │                                          │
 │  visual_sim(i) = 1 / (1 + L2_dist(i))    │
 │  text_boost(i) = norm_text[label(i)]     │
 │  TI_score(i)   = visual_sim(i)           │
 │               × (1 + δ·text_boost(i))    │
 │                  δ = CMEF_DELTA = 0.5    │
 └───────────────────┬──────────────────────┘
                     │
                     ▼
 ┌──────────────────────────────────────────┐
 │  SEG-PPR Image Graph Reranking           │
 │  (retrieve_with_graph_reranking)         │
 │                                          │
 │  ① index.reconstruct(idx) → E[i]         │
 │    fetch stored feature vectors          │
 │    L2-normalise → unit sphere            │
 │                                          │
 │  ② S = E · Eᵀ,  S[i,i] = 0               │
 │    kNN sparsify, clip negatives          │
 │    row-normalise → Ã                     │
 │                                          │
 │  ③ q = normalise(TI_scores)              │
 │                                          │
 │  ④ PPR: r* = (1−d)q + d·Ãᵀ·r*            │
 │                                          │
 │  ⑤ Sort by r*, return top-K images       │
 └───────────────────┬──────────────────────┘
                     │
                     ▼
       (image_paths, labels, ppr_scores)
```

---

## 5. Data Assets

```
app/rag_json/data/                         app/data/
├── plant_data.json          ← botanical   ├── plant_data.json    ← metadata API
├── plant_graph.json         ← medical/    ├── plant_graph.json   ← same graph
│                               ontology  ├── plant_images_db.json
├── [built by build_embeddings()]          └── plant_index_new.pkl ← image FAISS
│
├── faiss_index_full.index   ← text FAISS (IndexFlatIP/IVF/IVF-PQ)
├── plant_index_full.pkl     ← List[chunk_info dicts]
├── bm25_model_full.pkl      ← BM25Okapi
├── bm25_tokenized_corpus_full.pkl
│
├── species_mean_embeddings.pkl  ← HVDE artifact  {species → (1024,) unit vec}
├── species_chunks_map.pkl       ← GGEE artifact  {species → [chunk indices]}
└── chunk_embeddings.npy         ← SEG-PPR artifact  (N × 1024), float32, L2-norm
```

---

## 6. Novel Contributions Summary (for paper)

| # | Method | Where | What it solves |
|---|--------|--------|---------------|
| 1 | **ATR-Hybrid** | Query routing | Static retrieval ignores query semantics; ATR routes medical vs. botanical queries to matching chunk types and adapts dense/sparse weight via IDF entropy |
| 2 | **HVDE** | Query embedding | Modality gap — image evidence is lost after classification; HVDE projects visual predictions into BGE-M3 text space via per-species mean embeddings, gated by classifier confidence entropy |
| 3 | **GGEE** | Post-retrieval | Plant knowledge graph is used only at index time; GGEE expands retrieved evidence at query time with ontology neighbors (co-treatment / same-family) |
| 4 | **SEG-PPR** | Reranking (text) | All retrieval methods score chunks independently; SEG-PPR builds a kNN evidence graph and runs Personalized PageRank to promote mutually-coherent evidence clusters |
| 5 | **T→I + SEG-PPR** | Image reranking | Visual search ignores text context; T→I rescores images with RAG text relevance, then SEG-PPR coherence-reranks using reconstructed feature vectors |
