# graph_rag_system.py

import json
import pickle
import numpy as np
import os
import faiss
from typing import List, Dict, Any, Tuple, Optional
from sentence_transformers import SentenceTransformer
from google import genai
from google.genai import types
from rank_bm25 import BM25Okapi
from underthesea import word_tokenize
import time
from functools import lru_cache
from collections import defaultdict # NEW

from rag_json.config import RAGConfig

class VietnamesePlantRAG:
    """HVDE-GraphRAG: Hypothetical Visual Document Embedding with Graph-Guided
    Evidence Expansion and Semantic Evidence Graph Reranking.

    Novel contributions over standard hybrid RAG:
      1. ATR-Hybrid  — query-intent routing + IDF-entropy adaptive AW-RRF
      2. HVDE        — image predictions fused into the query embedding in
                       BGE-M3 text space (embedding-level, not score-level)
      3. GGEE        — graph-guided post-retrieval expansion via plant ontology
      4. SEG-PPR     — Semantic Evidence Graph with Personalized PageRank;
                       promotes collectively-coherent evidence, suppresses outliers
    """

    def __init__(self, cache_dir):
        print("🚀 Initializing HVDE-GraphRAG System...")

        print(f"📥 Loading BGE-M3 model: {RAGConfig.EMBEDDING_MODEL}...")
        self.embedding_model = SentenceTransformer(RAGConfig.EMBEDDING_MODEL, cache_folder=cache_dir)
        print("✅ BGE-M3 model loaded!")

        if not RAGConfig.GEMINI_API_KEY:
            raise ValueError("GEMINI_API_KEY is not set.")
        self.gemini_client = genai.Client(api_key=RAGConfig.GEMINI_API_KEY)

        # Chunk-level storage
        self.plant_index: List[Dict] = []
        self.embedding_dimension: Optional[int] = None

        # FAISS index
        self.faiss_index = None
        self.faiss_index_file = RAGConfig.EMBEDDINGS_FILE.replace('.pkl', '_faiss.index')

        # BM25
        self.tokenized_corpus: List[List[str]] = []
        self.bm25_model = None

        # HVDE: per-species mean embeddings in BGE-M3 space
        self.species_embeddings: Dict[str, np.ndarray] = {}
        # GGEE: species → list of chunk indices (for graph expansion injection)
        self.species_chunks_map: Dict[str, List[int]] = {}
        # GGEE: plant ontology graph
        self.plant_graph: Dict = {}
        # SEG-PPR: normalized chunk embedding matrix — shape (N, d)
        self.chunk_embeddings: Optional[np.ndarray] = None

        # Query cache
        self.query_cache: Dict = {}
        self.embedding_cache_size = 1000

        self.load_indexed_data()
        self._load_plant_graph()
        print("✅ HVDE-GraphRAG System initialized!")

    def _load_plant_graph(self):
        """Load the plant ontology graph for GGEE graph-guided expansion."""
        graph_path = RAGConfig.PLANT_GRAPH_PATH
        if not os.path.exists(graph_path):
            print(f"⚠️  Plant graph not found at {graph_path} — GGEE disabled.")
            return
        try:
            with open(graph_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            self.plant_graph = data.get('plant_graph', {})
            print(f"📊 Plant graph loaded: {len(self.plant_graph)} nodes (GGEE enabled)")
        except Exception as e:
            print(f"⚠️  Could not load plant graph: {e}")

    def _tokenize_vietnamese(self, text: str) -> List[str]:
        """Cached Vietnamese tokenization"""
        return word_tokenize(text.lower(), format="text").split()

    @lru_cache(maxsize=1000)
    def _cached_tokenize(self, text: str) -> tuple:
        """LRU cached tokenization for frequently used texts"""
        return tuple(self._tokenize_vietnamese(text))

    # MODIFIED: Renamed to be more specific
    def _create_medical_context(self, scientific_name: str, plant_graph_data: Dict) -> str:
        """Create medical-focused context text from the graph data."""
        context_parts = []
        plant_info = plant_graph_data.get('plant_info', {})
        vietnamese_name = plant_info.get('vietnamese_name')

        # Use Vietnamese name if available, otherwise scientific name
        display_name = vietnamese_name if vietnamese_name else scientific_name
        context_parts.append(f"Cây thuốc: {display_name} ({scientific_name})")

        treats_data = plant_graph_data.get('treats', {})
        if treats_data:
            context_parts.append("Công dụng chữa bệnh:")
            for condition, details in treats_data.items():
                prep = details.get('preparation', '')
                dose = details.get('dosage', '')
                condition_text = f"- Chữa {condition}"
                if prep: condition_text += f" (Cách dùng: {prep})"
                if dose: condition_text += f" (Liều dùng: {dose})"
                context_parts.append(condition_text)
        
        # Return None if no meaningful medical data was found
        return "\n".join(context_parts) if treats_data else None

    # NEW: Function to create context from the original metadata file
    def _create_botanical_context(self, scientific_name: str, plant_original_data: Dict) -> str:
        """Create general botanical context text from original metadata."""
        context_parts = []
        
        vietnamese_name = plant_original_data.get("Tên tiếng Việt", "")
        display_name = vietnamese_name if vietnamese_name else scientific_name
        context_parts.append(f"Cây: {display_name} ({scientific_name})")
        
        # Select relevant fields for the context
        fields_to_include = {
            "Mô tả": "Mô tả",
            "Sinh học & Sinh thái": "Sinh học và Sinh thái",
            "Phân bố": "Phân bố",
            "Giá trị": "Giá trị sử dụng",
            "Tên họ tiếng Việt": "Họ"
        }

        has_content = False
        for key, display_key in fields_to_include.items():
            value = plant_original_data.get(key)
            if value and value.lower() not in ["không có thông tin", ""]:
                context_parts.append(f"- {display_key}: {value}")
                has_content = True

        # Return None if no meaningful botanical data was found
        return "\n".join(context_parts) if has_content else None


    def has_meaningful_data(self, plant_full_data: Dict) -> bool:
        """Check if plant has meaningful medical data"""
        # This function is less critical now as we check context creation directly, but we keep it for now.
        return bool(plant_full_data.get('treats'))

    def build_faiss_index(self, embeddings: np.ndarray) -> faiss.Index:
        # ... (no changes in this function)
        dimension = embeddings.shape[1]
        n_embeddings = embeddings.shape[0]
        
        print(f"🔧 Building FAISS index for {n_embeddings} embeddings with dimension {dimension}")
        
        # Choose index type based on dataset size
        if n_embeddings < 1000:
            # Small dataset: use exact search
            index = faiss.IndexFlatIP(dimension)  # Inner Product for cosine similarity
            print("📊 Using exact search (IndexFlatIP) for small dataset")
            
        elif n_embeddings < 10000:
            # Medium dataset: use IVF with few clusters
            nlist = min(100, n_embeddings // 10)  # Number of clusters
            quantizer = faiss.IndexFlatIP(dimension)
            index = faiss.IndexIVFFlat(quantizer, dimension, nlist)
            print(f"📊 Using IVF index with {nlist} clusters for medium dataset")
            
        else:
            # Large dataset: use IVF with PQ compression
            nlist = min(1000, n_embeddings // 50)
            m = 8  # Number of subquantizers
            bits = 8  # Bits per subquantizer
            quantizer = faiss.IndexFlatIP(dimension)
            index = faiss.IndexIVFPQ(quantizer, dimension, nlist, m, bits)
            print(f"📊 Using IVF-PQ index with {nlist} clusters for large dataset")
        
        # Normalize embeddings for cosine similarity
        faiss.normalize_L2(embeddings)
        
        # Train index if needed
        if hasattr(index, 'train'):
            print("🎯 Training FAISS index...")
            index.train(embeddings)
        
        # Add embeddings to index
        print("📥 Adding embeddings to FAISS index...")
        index.add(embeddings)
        
        print("✅ FAISS index built successfully!")
        return index

    # MODIFIED: The core logic for building embeddings is now much more powerful.
    def build_embeddings(self, graph_json_file: str, original_json_file: str):
        """Build embeddings and FAISS index from multiple data sources."""
        print(f"📖 Loading medical graph data from {graph_json_file}")
        print(f"📖 Loading botanical data from {original_json_file}")
        
        start_time = time.time()
        
        try:
            with open(graph_json_file, 'r', encoding='utf-8') as f:
                graph_data = json.load(f).get('plant_graph', {})
            with open(original_json_file, 'r', encoding='utf-8') as f:
                original_data = json.load(f)
        except Exception as e:
            print(f"❌ Error loading JSON files: {e}")
            return

        # Create a lookup map from scientific name to the key in graph_data
        # This is crucial for linking the two datasets.
        s_name_to_graph_key = {
            entry.get('plant_info', {}).get('scientific_name'): key
            for key, entry in graph_data.items()
            if entry.get('plant_info', {}).get('scientific_name')
        }
        
        print(f"🌿 Processing {len(original_data)} plants from botanical source...")

        context_chunks = []
        plant_index_temp = []
        tokenized_corpus_temp = []

        for scientific_name, plant_entry in original_data.items():
            # 1. Create botanical context chunk
            botanical_context = self._create_botanical_context(scientific_name, plant_entry)
            if botanical_context:
                context_chunks.append(botanical_context)
                plant_index_temp.append({
                    'plant_name': scientific_name,
                    'vietnamese_name': plant_entry.get("Tên tiếng Việt", ""),
                    'chunk_type': 'botanical',
                    'context_text': botanical_context,
                    'original_data': plant_entry # Store the full original data
                })
                tokenized_corpus_temp.append(self._tokenize_vietnamese(botanical_context))

            # 2. Create medical context chunk (if available)
            graph_key = s_name_to_graph_key.get(scientific_name)
            if graph_key and graph_key in graph_data:
                medical_context = self._create_medical_context(scientific_name, graph_data[graph_key])
                if medical_context:
                    context_chunks.append(medical_context)
                    plant_index_temp.append({
                        'plant_name': scientific_name,
                        'vietnamese_name': graph_data[graph_key].get('plant_info', {}).get('vietnamese_name', ""),
                        'chunk_type': 'medical',
                        'context_text': medical_context,
                        'original_data': graph_data[graph_key] # Store the full graph data
                    })
                    tokenized_corpus_temp.append(self._tokenize_vietnamese(medical_context))

        if not context_chunks:
            print("❌ No context chunks could be created from the data!")
            return

        print(f"📊 Created {len(context_chunks)} total context chunks for embedding.")

        # --- The rest of the function is the same, it just operates on the new `context_chunks` ---
        print("🔍 Generating BGE-M3 embeddings in batches...")
        batch_size = 4
        all_embeddings = []
        import torch
        with torch.no_grad():
            for i in range(0, len(context_chunks), batch_size):
                batch_texts = context_chunks[i:i + batch_size]
                batch_embeddings = self.embedding_model.encode(
                    batch_texts, 
                    show_progress_bar=True,
                    convert_to_numpy=True
                )
                all_embeddings.append(batch_embeddings)
                print(f"   ✓ Embedded batch {i//batch_size + 1}/{(len(context_chunks) + batch_size - 1)//batch_size}")
        
        plant_embeddings = np.vstack(all_embeddings)
        self.embedding_dimension = plant_embeddings.shape[1]

        # build_faiss_index() calls faiss.normalize_L2(embeddings) in-place,
        # so plant_embeddings IS unit-normalized after this call.
        self.faiss_index = self.build_faiss_index(plant_embeddings)
        self.plant_index = plant_index_temp

        # SEG-PPR: store the unit-normalized embedding matrix for graph reranking
        self.chunk_embeddings = plant_embeddings.copy()

        # ── HVDE: compute per-species mean embeddings in BGE-M3 space ─────────
        # plant_embeddings is now normalized (unit sphere). Build a mapping
        # species → mean(chunk_embeddings), then re-normalize the mean.
        print("🧠 Computing per-species mean embeddings for HVDE...")
        species_chunks_map: Dict[str, List[int]] = defaultdict(list)
        for idx, chunk_info in enumerate(plant_index_temp):
            species_chunks_map[chunk_info['plant_name']].append(idx)

        species_embeddings: Dict[str, np.ndarray] = {}
        for species, chunk_indices in species_chunks_map.items():
            vecs = plant_embeddings[chunk_indices]          # (n_chunks, d), normalized
            mean_vec = vecs.mean(axis=0).astype(np.float32)
            norm = np.linalg.norm(mean_vec)
            if norm > 1e-10:
                mean_vec /= norm
            species_embeddings[species] = mean_vec

        self.species_embeddings = species_embeddings
        self.species_chunks_map = dict(species_chunks_map)
        print(f"   ✓ HVDE embeddings built for {len(species_embeddings)} species")
        # ─────────────────────────────────────────────────────────────────────

        print("🔍 Building BM25 index...")
        self.tokenized_corpus = tokenized_corpus_temp
        self.bm25_model = BM25Okapi(self.tokenized_corpus)

        self.save_indexed_data()

        total_time = time.time() - start_time
        print(f"✅ HVDE-GraphRAG indexes built for {len(context_chunks)} chunks "
              f"in {total_time:.2f}s")

    def save_indexed_data(self):
        try:
            os.makedirs(os.path.dirname(RAGConfig.EMBEDDINGS_FILE), exist_ok=True)

            faiss.write_index(self.faiss_index, self.faiss_index_file)

            with open(RAGConfig.PLANT_INDEX_FILE, 'wb') as f:
                pickle.dump(self.plant_index, f)
            with open(RAGConfig.BM25_CORPUS_FILE, 'wb') as f:
                pickle.dump(self.tokenized_corpus, f)
            with open(RAGConfig.BM25_MODEL_FILE, 'wb') as f:
                pickle.dump(self.bm25_model, f)

            # HVDE artifacts
            with open(RAGConfig.SPECIES_EMBEDDINGS_FILE, 'wb') as f:
                pickle.dump(self.species_embeddings, f)
            with open(RAGConfig.SPECIES_CHUNKS_MAP_FILE, 'wb') as f:
                pickle.dump(self.species_chunks_map, f)

            # SEG-PPR: unit-normalized chunk embedding matrix
            if self.chunk_embeddings is not None:
                np.save(RAGConfig.CHUNK_EMBEDDINGS_FILE, self.chunk_embeddings)
                print(f"   ✓ SEG-PPR chunk embeddings saved: {self.chunk_embeddings.shape}")

            meta_info = {'embedding_dimension': self.embedding_dimension}
            with open(RAGConfig.EMBEDDINGS_FILE.replace('.pkl', '_meta.pkl'), 'wb') as f:
                pickle.dump(meta_info, f)

            print("💾 HVDE-GraphRAG indexes saved successfully!")

        except Exception as e:
            print(f"❌ Error saving indexed data: {e}")

    def load_indexed_data(self):
        try:
            core_files = [
                self.faiss_index_file,
                RAGConfig.PLANT_INDEX_FILE,
                RAGConfig.BM25_CORPUS_FILE,
                RAGConfig.BM25_MODEL_FILE,
            ]
            if not all(os.path.exists(f) for f in core_files):
                print("⚠️  No complete indexed data found — rebuild required.")
                return

            self.faiss_index = faiss.read_index(self.faiss_index_file)

            meta_file = RAGConfig.EMBEDDINGS_FILE.replace('.pkl', '_meta.pkl')
            if os.path.exists(meta_file):
                with open(meta_file, 'rb') as f:
                    self.embedding_dimension = pickle.load(f)['embedding_dimension']

            with open(RAGConfig.PLANT_INDEX_FILE, 'rb') as f:
                self.plant_index = pickle.load(f)
            with open(RAGConfig.BM25_CORPUS_FILE, 'rb') as f:
                self.tokenized_corpus = pickle.load(f)
            with open(RAGConfig.BM25_MODEL_FILE, 'rb') as f:
                self.bm25_model = pickle.load(f)

            # HVDE artifacts (optional — absent on first upgrade from old indexes)
            if os.path.exists(RAGConfig.SPECIES_EMBEDDINGS_FILE):
                with open(RAGConfig.SPECIES_EMBEDDINGS_FILE, 'rb') as f:
                    self.species_embeddings = pickle.load(f)
                print(f"   ✓ HVDE embeddings loaded for {len(self.species_embeddings)} species")
            else:
                print("   ⚠️  HVDE species embeddings not found — rebuild indexes to enable HVDE")

            if os.path.exists(RAGConfig.SPECIES_CHUNKS_MAP_FILE):
                with open(RAGConfig.SPECIES_CHUNKS_MAP_FILE, 'rb') as f:
                    self.species_chunks_map = pickle.load(f)

            # SEG-PPR artifact (optional — absent on first upgrade from old indexes)
            if os.path.exists(RAGConfig.CHUNK_EMBEDDINGS_FILE):
                self.chunk_embeddings = np.load(RAGConfig.CHUNK_EMBEDDINGS_FILE)
                print(f"   ✓ SEG-PPR chunk embeddings loaded: {self.chunk_embeddings.shape}")
            else:
                print("   ⚠️  SEG-PPR chunk embeddings not found — rebuild indexes to enable SEG-PPR")

            print(f"📥 Loaded HVDE-GraphRAG indexes: {len(self.plant_index)} chunks, "
                  f"{len(self.species_embeddings)} species")

        except Exception as e:
            print(f"⚠️  Could not load indexed data: {e}")

    # =========================================================================
    # HVDE: Hypothetical Visual Document Embedding
    # =========================================================================

    def _compute_hvde(
        self,
        visual_priors: Dict[str, float],
    ) -> Tuple[Optional[np.ndarray], float]:
        """Compute HVDE and the confidence gate β.

        Maps image classifier predictions into the BGE-M3 text embedding space
        by taking a confidence-weighted mean of stored per-species embeddings,
        then normalising back to the unit sphere.

        The gate β is the normalised certainty of the prediction distribution:
            β = 1 − H(conf) / log K

        where H is the Shannon entropy of the confidence scores and K is the
        number of predicted species. β = 1 when the classifier is perfectly
        certain; β = 0 when the distribution is uniform.

        Returns:
            (hvde, beta) — hvde is None if no valid species embeddings found.
        """
        if not self.species_embeddings:
            return None, 0.0

        valid = {s: c for s, c in visual_priors.items()
                 if s in self.species_embeddings and c > 0}
        if not valid:
            return None, 0.0

        # Normalise confidences to a proper probability distribution
        total = sum(valid.values())
        p = {s: c / total for s, c in valid.items()}

        # Confidence-weighted mean of unit-sphere species embeddings
        d = self.embedding_dimension
        hvde = np.zeros(d, dtype=np.float32)
        for species, weight in p.items():
            hvde += weight * self.species_embeddings[species]

        # Project back onto the unit sphere
        norm = np.linalg.norm(hvde)
        if norm < 1e-10:
            return None, 0.0
        hvde /= norm

        # Confidence gate via normalised entropy
        H = -sum(prob * np.log(prob + 1e-12) for prob in p.values())
        H_max = np.log(max(len(p), 2))          # avoid log(1) = 0
        raw_beta = 1.0 - (H / H_max) if H_max > 0 else 1.0
        beta = float(np.clip(raw_beta, RAGConfig.HVDE_MIN_BETA, RAGConfig.HVDE_MAX_BETA))

        return hvde, beta

    def _fuse_query_with_hvde(
        self,
        q_text: np.ndarray,
        visual_priors: Optional[Dict[str, float]],
    ) -> Tuple[np.ndarray, float]:
        """Fuse text query embedding with HVDE (if visual_priors provided).

        Performs a soft interpolation on the unit sphere:
            q_fused = normalize( (1−β)·q_text + β·HVDE )

        When β=0 (no image or uniform predictions), q_fused = q_text exactly.

        Returns:
            (q_fused, beta_used)
        """
        if not visual_priors:
            return q_text, 0.0

        hvde, beta = self._compute_hvde(visual_priors)
        if hvde is None or beta <= 0:
            return q_text, 0.0

        blended = (1.0 - beta) * q_text[0] + beta * hvde
        norm = np.linalg.norm(blended)
        if norm < 1e-10:
            return q_text, 0.0

        blended /= norm
        q_fused = blended.reshape(1, -1).astype(np.float32)
        print(f"🔀 HVDE fusion: β={beta:.3f} "
              f"(top species: {max(visual_priors, key=visual_priors.get)})")
        return q_fused, beta

    # =========================================================================
    # GGEE: Graph-Guided Evidence Expansion
    # =========================================================================

    def _get_graph_neighbors(self, species: str, query_intent: str) -> List[str]:
        """Return graph-neighbor species names for GGEE expansion.

        Medical queries  → species sharing treated conditions (co-treatment graph).
        Botanical queries → species in the same taxonomic family.
        General queries  → union of both.
        """
        if not self.plant_graph:
            return []

        # Locate this species' node in the graph
        my_entry = next(
            (entry for entry in self.plant_graph.values()
             if entry.get('plant_info', {}).get('scientific_name') == species),
            None,
        )
        if my_entry is None:
            return []

        neighbors: List[str] = []

        if query_intent in ('medical', 'general'):
            my_conditions = set(my_entry.get('treats', {}).keys())
            if my_conditions:
                for entry in self.plant_graph.values():
                    other = entry.get('plant_info', {}).get('scientific_name', '')
                    if other and other != species:
                        shared = my_conditions & set(entry.get('treats', {}).keys())
                        if shared:
                            neighbors.append(other)

        if query_intent in ('botanical', 'general'):
            my_family = my_entry.get('plant_info', {}).get('family', '')
            if my_family:
                for entry in self.plant_graph.values():
                    other = entry.get('plant_info', {}).get('scientific_name', '')
                    other_family = entry.get('plant_info', {}).get('family', '')
                    if other and other != species and other_family == my_family:
                        if other not in neighbors:
                            neighbors.append(other)

        return neighbors[: RAGConfig.GRAPH_EXPANSION_K]

    def _graph_expand_results(
        self,
        fused_results: List[Tuple[int, float]],
        query_intent: str,
    ) -> List[Tuple[int, float]]:
        """Expand retrieved results with chunks from graph-neighbor species.

        For each top-retrieved species, finds ontology neighbors (co-treatment
        partners or same-family plants) and injects their chunks with a
        GRAPH_EXPANSION_DISCOUNT applied to the current max score.
        This ensures related species surface for comparative queries without
        overwhelming the primary evidence.
        """
        if not RAGConfig.USE_GRAPH_EXPANSION or not self.plant_graph:
            return fused_results
        if not fused_results:
            return fused_results

        # Identify top species by aggregated score
        species_scores: Dict[str, float] = defaultdict(float)
        for doc_idx, score in fused_results:
            if doc_idx < len(self.plant_index):
                species_scores[self.plant_index[doc_idx]['plant_name']] += score

        top_species = sorted(species_scores, key=species_scores.get, reverse=True)[:3]
        retrieved_species = set(species_scores.keys())

        # Collect neighbor species not already retrieved
        neighbor_species: List[str] = []
        for sp in top_species:
            for nb in self._get_graph_neighbors(sp, query_intent):
                if nb not in retrieved_species and nb not in neighbor_species:
                    neighbor_species.append(nb)

        if not neighbor_species:
            return fused_results

        # Inject neighbor chunks with discounted score
        max_score = max(score for _, score in fused_results)
        discount = RAGConfig.GRAPH_EXPANSION_DISCOUNT
        injected_score = max_score * discount

        already_indexed = {idx for idx, _ in fused_results}
        expanded = list(fused_results)

        for nb in neighbor_species:
            for chunk_idx in self.species_chunks_map.get(nb, []):
                if chunk_idx not in already_indexed:
                    expanded.append((chunk_idx, injected_score))
                    already_indexed.add(chunk_idx)

        print(f"🌐 GGEE: expanded with {len(neighbor_species)} neighbor species "
              f"({len(expanded) - len(fused_results)} new chunks injected)")
        return sorted(expanded, key=lambda x: x[1], reverse=True)

    # =========================================================================
    # SEG-PPR: Semantic Evidence Graph with Personalized PageRank
    # Novel contribution: collective evidence coherence reranking.
    # Retrieved chunks are nodes; edges are cosine similarities in BGE-M3 space.
    # PPR propagates initial AW-RRF relevance through the graph so that
    # mutually-reinforcing chunks rise and isolated outliers fall.
    # =========================================================================

    def _personalized_pagerank(
        self,
        sim_matrix: np.ndarray,
        teleport: np.ndarray,
        damping: float,
        max_iter: int,
        tol: float,
    ) -> np.ndarray:
        """Iterative Personalized PageRank on a pre-built similarity graph.

        Solves  r* = (1 - d) * q  +  d * Ã^T * r*  by power iteration, where:
          - q       : teleport distribution (normalised AW-RRF scores)
          - Ã       : row-normalised adjacency matrix (kNN cosine similarities)
          - d       : damping factor (RAGConfig.SEG_DAMPING)

        Args:
            sim_matrix: (N, N) float32 — row-normalised kNN adjacency.
            teleport:   (N,)   float32 — probability distribution over nodes.
            damping:    Damping factor d ∈ (0, 1).
            max_iter:   Maximum power-iteration steps.
            tol:        L1 convergence tolerance.

        Returns:
            (N,) PPR scores.
        """
        r = teleport.copy()
        for _ in range(max_iter):
            r_new = (1.0 - damping) * teleport + damping * (sim_matrix.T @ r)
            if np.abs(r_new - r).sum() < tol:
                break
            r = r_new
        return r_new

    def _semantic_graph_rerank(
        self,
        fused_results: List[Tuple[int, float]],
    ) -> List[Tuple[int, float]]:
        """SEG-PPR reranking over the candidate evidence set.

        Algorithm:
          1. Extract candidate chunk indices and their AW-RRF scores.
          2. Fetch unit-normalized BGE-M3 embeddings for each candidate.
          3. Build a sparse kNN cosine-similarity graph over candidates.
          4. Run PPR with AW-RRF scores as the teleport distribution.
          5. Return candidates sorted by PPR score.

        Degrades gracefully to the input order if chunk_embeddings unavailable
        or if the candidate set is too small to form a meaningful graph.
        """
        if self.chunk_embeddings is None:
            return fused_results
        if len(fused_results) < 2:
            return fused_results

        n = len(fused_results)
        k_neighbors = min(RAGConfig.SEG_K_NEIGHBORS, n - 1)

        # Collect per-candidate index and raw score
        indices = np.array([doc_idx for doc_idx, _ in fused_results], dtype=np.int64)
        raw_scores = np.array([score for _, score in fused_results], dtype=np.float32)

        # Guard against out-of-range indices
        valid_mask = indices < len(self.chunk_embeddings)
        if not valid_mask.all():
            indices = indices[valid_mask]
            raw_scores = raw_scores[valid_mask]
            if len(indices) < 2:
                return fused_results
            n = len(indices)
            k_neighbors = min(RAGConfig.SEG_K_NEIGHBORS, n - 1)

        # Retrieve unit-normalized embeddings for candidates — shape (n, d)
        E = self.chunk_embeddings[indices]  # already L2-normalised

        # Full pairwise cosine similarity (small n, so dense is fine)
        S = (E @ E.T).astype(np.float32)   # (n, n), values in [-1, 1]
        np.fill_diagonal(S, 0.0)            # no self-loops

        # Sparsify: keep top-k_neighbors per row, zero the rest
        if k_neighbors < n - 1:
            kth_vals = np.partition(S, -(k_neighbors + 1), axis=1)[:, -(k_neighbors + 1)]
            S[S < kth_vals[:, None]] = 0.0

        # Shift negative similarities to [0, 1] then row-normalise → Ã
        S = np.clip(S, 0.0, None)
        row_sums = S.sum(axis=1, keepdims=True)
        row_sums[row_sums == 0] = 1.0      # avoid division by zero (isolated nodes)
        A_tilde = S / row_sums             # row-stochastic adjacency

        # Teleport distribution: normalised AW-RRF scores
        q = raw_scores - raw_scores.min()
        q_sum = q.sum()
        q = q / q_sum if q_sum > 1e-10 else np.ones(n, dtype=np.float32) / n

        # Personalized PageRank
        ppr_scores = self._personalized_pagerank(
            A_tilde, q,
            RAGConfig.SEG_DAMPING,
            RAGConfig.SEG_MAX_ITER,
            RAGConfig.SEG_CONVERGENCE_TOL,
        )

        # Rebuild result list sorted by PPR score
        reranked = sorted(
            zip(indices.tolist(), ppr_scores.tolist()),
            key=lambda x: x[1],
            reverse=True,
        )
        print(f"🕸️  SEG-PPR: reranked {n} candidates "
              f"(k={k_neighbors}, d={RAGConfig.SEG_DAMPING})")
        return reranked

    # =========================================================================
    # Standard fusion helpers (kept for ablation baseline)
    # =========================================================================

    def _reciprocal_rank_fusion(self, ranked_lists: List[List[Tuple[int, float]]]) -> List[Tuple[int, float]]:
        """Standard equal-weight RRF (kept as baseline for ablation studies)."""
        fused_scores = {}
        k = RAGConfig.RRF_K

        for ranked_list in ranked_lists:
            for rank, (doc_idx, _) in enumerate(ranked_list):
                fused_scores[doc_idx] = fused_scores.get(doc_idx, 0.0) + 1.0 / (k + rank + 1)

        sorted_fused_scores = sorted(fused_scores.items(), key=lambda item: item[1], reverse=True)
        return sorted_fused_scores

    # -------------------------------------------------------------------------
    # ATR-Hybrid: Adaptive Type-Routed Hybrid Retrieval
    # Novel contribution for scientific paper.
    # Three improvements over standard RRF:
    #   1. Query intent classification → chunk-type routing (boost matching chunks)
    #   2. IDF-entropy adaptive alpha → dynamic dense/sparse weighting
    #   3. Adaptive Weighted RRF replaces equal-weight RRF
    # -------------------------------------------------------------------------

    def _classify_query_intent(self, query: str) -> str:
        """Classify query intent as 'medical', 'botanical', or 'general'.

        Maps the query to the two chunk types stored in the index so that
        retrieval can be steered toward the most relevant chunk partition.
        """
        medical_keywords = [
            'chữa', 'trị', 'bệnh', 'thuốc', 'uống', 'liều', 'chế biến',
            'y học', 'công dụng', 'dùng', 'điều trị', 'chứng', 'đau', 'sốt',
            'viêm', 'nhiễm', 'độc', 'lành', 'phòng', 'tác dụng', 'chữa bệnh',
        ]
        botanical_keywords = [
            'mô tả', 'đặc điểm', 'phân bố', 'sinh học', 'sinh thái',
            'họ', 'lá', 'hoa', 'quả', 'thân', 'rễ', 'cành', 'vỏ',
            'hình dạng', 'màu sắc', 'kích thước', 'chiều cao', 'phân loại',
        ]
        q_lower = query.lower()
        med_score  = sum(1 for kw in medical_keywords  if kw in q_lower)
        bot_score  = sum(1 for kw in botanical_keywords if kw in q_lower)
        if med_score > bot_score:
            return 'medical'
        if bot_score > med_score:
            return 'botanical'
        return 'general'

    def _compute_adaptive_alpha(self, query_tokens: List[str]) -> float:
        """Compute alpha (sparse weight) from mean IDF of query tokens.

        Intuition:
        - Queries with rare, domain-specific terms have high mean IDF
          → lexical precision matters more → higher alpha (trust BM25)
        - Short semantic queries have low mean IDF
          → embedding similarity matters more → lower alpha (trust FAISS)

        Output is clamped to [0.2, 0.8] so neither retriever is ignored.
        """
        if not self.bm25_model or not query_tokens:
            return 0.5

        idf_map = getattr(self.bm25_model, 'idf', {})
        idfs = [idf_map[tok] for tok in query_tokens if tok in idf_map and idf_map[tok] > 0]

        if not idfs:
            return 0.3  # out-of-vocab query → lean on dense

        mean_idf = float(np.mean(idfs))
        # Soft mapping via x/(x+c): output 0 when mean_idf→0, output 1 when mean_idf→∞
        # IDF_CALIBRATION calibrated so that mean_idf≈c gives alpha≈0.5
        raw_alpha = mean_idf / (mean_idf + RAGConfig.IDF_CALIBRATION)
        alpha = 0.2 + 0.6 * raw_alpha   # remap [0,1] → [0.2, 0.8]
        return float(alpha)

    def _chunk_type_boost(
        self,
        ranked_list: List[Tuple[int, float]],
        preferred_type: str,
        boost_factor: float = None,
    ) -> List[Tuple[int, float]]:
        """Boost raw scores of chunks whose type matches the query intent.

        Operates on raw retrieval scores *before* rank-based fusion so that
        boosted chunks naturally rise in rank, increasing their RRF contribution.
        The list is re-sorted after boosting.
        """
        if boost_factor is None:
            boost_factor = RAGConfig.CHUNK_TYPE_BOOST

        if not preferred_type or preferred_type == 'general':
            return ranked_list

        boosted = []
        for doc_idx, score in ranked_list:
            if doc_idx < len(self.plant_index):
                if self.plant_index[doc_idx].get('chunk_type') == preferred_type:
                    score = score * boost_factor
            boosted.append((doc_idx, score))

        return sorted(boosted, key=lambda x: x[1], reverse=True)

    def _adaptive_weighted_rrf(
        self,
        dense_results: List[Tuple[int, float]],
        sparse_results: List[Tuple[int, float]],
        alpha: float,
    ) -> List[Tuple[int, float]]:
        """Adaptive Weighted Reciprocal Rank Fusion (AW-RRF).

        Extends standard RRF by replacing the implicit 0.5/0.5 equal weight
        with an adaptive split controlled by ``alpha``:

            score(d) = (1-alpha) * 1/(k + rank_dense(d))
                     +    alpha  * 1/(k + rank_sparse(d))

        where alpha is derived from query IDF entropy (see _compute_adaptive_alpha).
        When alpha=0.5 this reduces exactly to standard RRF (up to the 1/(2(k+r))
        constant, which cancels in ranking).
        """
        k = RAGConfig.RRF_K
        fused: Dict[int, float] = {}

        for rank, (doc_idx, _) in enumerate(dense_results):
            fused[doc_idx] = fused.get(doc_idx, 0.0) + (1.0 - alpha) / (k + rank + 1)

        for rank, (doc_idx, _) in enumerate(sparse_results):
            fused[doc_idx] = fused.get(doc_idx, 0.0) + alpha / (k + rank + 1)

        return sorted(fused.items(), key=lambda x: x[1], reverse=True)

    def optimized_dense_search(
        self,
        query: str,
        top_k: int,
        precomputed_embedding: Optional[np.ndarray] = None,
    ) -> List[Tuple[int, float]]:
        """FAISS dense search.

        Args:
            query: Raw query string (used for encoding + caching when no
                   precomputed_embedding is supplied).
            top_k: Number of candidates to return.
            precomputed_embedding: Optional (1, d) float32 array — the HVDE-fused
                query embedding. When provided, encoding is skipped and the result
                is NOT cached (since it varies with visual_priors).
        """
        if self.faiss_index is None:
            print("❌ FAISS index not available.")
            return []

        # ── Path A: pre-computed embedding supplied (HVDE-fused) ─────────────
        if precomputed_embedding is not None:
            start = time.time()
            sims, indices = self.faiss_index.search(precomputed_embedding, top_k * 2)
            results = [
                (int(idx), float(sim))
                for sim, idx in zip(sims[0], indices[0])
                if sim >= RAGConfig.MIN_SIMILARITY_THRESHOLD and idx != -1
            ]
            print(f"FAISS (HVDE) search in {time.time()-start:.3f}s, "
                  f"{len(results)} results")
            return results

        # ── Path B: encode query string, use cache ────────────────────────────
        cache_key = f"dense_{hash(query)}_{top_k}"
        if cache_key in self.query_cache:
            return self.query_cache[cache_key]

        start = time.time()
        query_embedding = self.embedding_model.encode([query], convert_to_numpy=True)
        faiss.normalize_L2(query_embedding)

        sims, indices = self.faiss_index.search(query_embedding, top_k * 2)
        results = [
            (int(idx), float(sim))
            for sim, idx in zip(sims[0], indices[0])
            if sim >= RAGConfig.MIN_SIMILARITY_THRESHOLD and idx != -1
        ]

        if len(self.query_cache) < self.embedding_cache_size:
            self.query_cache[cache_key] = results

        print(f"FAISS search in {time.time()-start:.3f}s, {len(results)} results")
        return results
        
    def hybrid_search(
        self,
        query: str,
        top_k: int = None,
        visual_priors: Optional[Dict[str, float]] = None,
    ) -> Tuple[List[Tuple[Dict, float]], Dict[str, float]]:
        """HVDE-GraphRAG retrieval pipeline.

        Steps:
          1. ATR: Classify query intent for chunk-type routing.
          2. HVDE: Fuse text query embedding with image predictions in BGE-M3
             space using a confidence-entropy gate β.
          3. Dense search using the HVDE-fused query embedding.
          4. Sparse search (BM25) on text query tokens.
          5. ATR: Chunk-type boosting on both ranked lists.
          6. ATR: IDF-entropy adaptive alpha computation.
          7. AW-RRF: Adaptive Weighted Reciprocal Rank Fusion.
          8. GGEE: Graph-guided expansion with ontology neighbors.
          9. SEG-PPR: Personalized PageRank over kNN evidence graph.
         10. Compute per-species text scores (T→I payload for image re-ranking).

        Returns:
            (chunk_results, species_text_scores)
            - chunk_results: top-k (chunk_info_dict, score) pairs for LLM context
            - species_text_scores: {species: aggregated_score} for T→I fusion
        """
        if top_k is None:
            top_k = RAGConfig.TOP_K_RETRIEVAL

        if self.faiss_index is None or self.bm25_model is None:
            print("❌ Indexes not available.")
            return [], {}

        candidate_k = top_k * 3

        # ── Step 1: ATR query intent classification ────────────────────────
        query_intent = self._classify_query_intent(query)
        print(f"🎯 Query intent: {query_intent}")

        # ── Step 2: HVDE — fuse text embedding with visual predictions ─────
        q_text = self.embedding_model.encode([query], convert_to_numpy=True)
        faiss.normalize_L2(q_text)
        q_final, hvde_beta = self._fuse_query_with_hvde(q_text, visual_priors)

        # ── Step 3: Dense retrieval with HVDE-fused query ─────────────────
        print("🚀 Dense retrieval (HVDE-fused query)...")
        precomp = q_final if hvde_beta > 0 else None
        dense_ranked_list = self.optimized_dense_search(query, candidate_k,
                                                        precomputed_embedding=precomp)

        # ── Step 4: Sparse retrieval (text tokens only — no image signal) ──
        print("🔍 Sparse retrieval (BM25)...")
        tokenized_query = self._tokenize_vietnamese(query)
        sparse_cache_key = f"sparse_{hash(query)}_{candidate_k}"
        if sparse_cache_key in self.query_cache:
            sparse_ranked_list = self.query_cache[sparse_cache_key]
        else:
            bm25_scores = self.bm25_model.get_scores(tokenized_query)
            sparse_ranked_list = []
            for idx in np.argsort(bm25_scores)[::-1]:
                if bm25_scores[idx] > 0:
                    sparse_ranked_list.append((int(idx), float(bm25_scores[idx])))
                if len(sparse_ranked_list) >= candidate_k:
                    break
            if len(self.query_cache) < self.embedding_cache_size:
                self.query_cache[sparse_cache_key] = sparse_ranked_list

        # ── Step 5: ATR chunk-type boosting ───────────────────────────────
        if query_intent != 'general':
            dense_ranked_list  = self._chunk_type_boost(dense_ranked_list,  query_intent)
            sparse_ranked_list = self._chunk_type_boost(sparse_ranked_list, query_intent)

        # ── Step 6: IDF-entropy adaptive alpha ────────────────────────────
        alpha = self._compute_adaptive_alpha(tokenized_query)
        print(f"   AW-RRF α={alpha:.3f}  HVDE β={hvde_beta:.3f}")

        # ── Step 7: Adaptive Weighted RRF ─────────────────────────────────
        print("🔄 AW-RRF fusion...")
        fused_results = self._adaptive_weighted_rrf(dense_ranked_list, sparse_ranked_list, alpha)

        # ── Step 8: GGEE — graph-guided evidence expansion ─────────────────
        if RAGConfig.USE_GRAPH_EXPANSION:
            fused_results = self._graph_expand_results(fused_results, query_intent)

        # ── Step 9: SEG-PPR — collective evidence graph reranking ──────────
        # Build a kNN cosine-similarity graph over the full candidate set and
        # run Personalized PageRank to promote mutually-coherent evidence.
        fused_results = self._semantic_graph_rerank(fused_results)

        # ── Step 10: T→I species text scores ──────────────────────────────
        species_text_scores: Dict[str, float] = defaultdict(float)
        for doc_idx, score in fused_results:
            if doc_idx < len(self.plant_index):
                species_text_scores[self.plant_index[doc_idx]['plant_name']] += score

        # ── Final top-k selection ──────────────────────────────────────────
        final_results: List[Tuple[Dict, float]] = []
        seen: set = set()
        for doc_idx, score in fused_results:
            if len(final_results) >= top_k:
                break
            if doc_idx not in seen and doc_idx < len(self.plant_index):
                seen.add(doc_idx)
                final_results.append((self.plant_index[doc_idx], score))

        seg_active = self.chunk_embeddings is not None
        print(f"✅ HVDE-GraphRAG returned {len(final_results)} chunks "
              f"(intent={query_intent}, α={alpha:.3f}, β={hvde_beta:.3f}, "
              f"SEG-PPR={'on' if seg_active else 'off'})")
        return final_results, dict(species_text_scores)

    # MODIFIED: This function now intelligently groups chunks by plant.
    def build_context_for_generation(self, search_results: List[Tuple[Dict, float]]) -> str:
        """Build context by grouping retrieved chunks by plant."""
        if not search_results:
            return "Không tìm thấy thông tin cây thuốc phù hợp."

        # Group contexts by plant name to avoid redundancy
        grouped_contexts = defaultdict(list)
        for chunk_info, score in search_results:
            plant_name = chunk_info['plant_name']
            grouped_contexts[plant_name].append((chunk_info, score))

        context_parts = ["THÔNG TIN LIÊN QUAN TỪ CÁC LOÀI CÂY:\n"]
        
        plant_counter = 1
        for plant_name, chunks in grouped_contexts.items():
            # Get the best vietnamese name available for display
            v_name = next((c[0]['vietnamese_name'] for c in chunks if c[0]['vietnamese_name']), '')
            display_name = f"{v_name} ({plant_name})" if v_name else plant_name
            
            context_parts.append(f"--- Cây {plant_counter}: {display_name} ---")
            
            # Sort chunks by score descending to show most relevant first
            chunks.sort(key=lambda x: x[1], reverse=True)
            
            for chunk_info, score in chunks:
                chunk_type = chunk_info.get('chunk_type', 'general')
                context_text = chunk_info['context_text']
                
                # Remove the first line of the context text as we already have the header
                context_text_body = "\n".join(context_text.split("\n")[1:])
                
                # Add a header for the type of information
                if chunk_type == 'medical':
                    context_parts.append("[Thông tin Y học]")
                elif chunk_type == 'botanical':
                    context_parts.append("[Thông tin Thực vật học]")
                
                context_parts.append(context_text_body)
                context_parts.append(f"(Độ liên quan của đoạn này: {score:.3f})")
                context_parts.append("") # Add a blank line for readability
            
            plant_counter += 1
            
        return "\n".join(context_parts)
    
    def generate_answer(self, question: str, context: str) -> str:
        # ... (no changes in this function)
        # The prompt is general enough to work perfectly with the new, richer context.
        system_prompt = """
Bạn là chuyên gia y học cổ truyền Việt Nam với nhiều năm kinh nghiệm. Nhiệm vụ của bạn là trả lời câu hỏi về cây thuốc dựa trên thông tin được cung cấp.

YÊU CẦU:
1. Trả lời bằng tiếng Việt tự nhiên và dễ hiểu.
2. Dựa trên thông tin được cung cấp, không thêm kiến thức bên ngoài nếu không được yêu cầu rõ ràng.
3. Đưa ra lời khuyên thực tế về cách sử dụng, liều dùng và cách chế biến cụ thể.
4. Nếu có nhiều lựa chọn, sắp xếp theo mức độ phù hợp hoặc ưu tiên.
5. Luôn khuyên tham khảo ý kiến chuyên gia y tế trước khi áp dụng.

LƯU Ý AN TOÀN:
- Nhấn mạnh tầm quan trọng của việc tham khảo bác sĩ/thầy thuốc.
- Cảnh báo về liều dùng và cách sử dụng an toàn.
- Không khuyến khích tự điều trị cho các bệnh nghiêm trọng.
"""

        user_prompt = f"""
Câu hỏi: {question}

{context}

Hãy trả lời câu hỏi dựa trên thông tin cây thuốc ở trên. Cung cấp thông tin chi tiết về:
- Cây thuốc phù hợp nhất.
- Cách chế biến và sử dụng.
- Liều dùng cụ thể.
- Lưu ý an toàn.
"""

        try:
            contents = [
                types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=user_prompt)],
                ),
            ]
            
            generate_content_config = types.GenerateContentConfig(
                system_instruction=[types.Part.from_text(text=system_prompt)],
                temperature=0.3,
            )
            
            response = self.gemini_client.models.generate_content(
                model=RAGConfig.GEMINI_MODEL,
                contents=contents,
                config=generate_content_config,
            )
            
            return response.text
            
        except Exception as e:
            print(f"❌ Lỗi khi tạo câu trả lời từ Gemini: {e}")
            return f"Xin lỗi, tôi gặp sự cố khi tạo câu trả lời. Vui lòng thử lại sau. (Lỗi: {e})"

    def query(
        self,
        question: str,
        visual_priors: Optional[Dict[str, float]] = None,
    ) -> Dict[str, Any]:
        """Run a full HVDE-GraphRAG query.

        Args:
            question: Natural-language question (Vietnamese or English).
            visual_priors: Optional {scientific_name: classifier_confidence} from
                the image classifier. Enables HVDE embedding-level fusion.
                The returned dict includes 'species_text_scores' for the caller
                to forward to ImageRetrievalSystem.retrieve_with_text_guidance()
                for T→I image re-ranking.
        """
        print(f"🔍 HVDE-GraphRAG query: {question}")
        start_time = time.time()

        query_intent = self._classify_query_intent(question)
        tokenized_q  = self._tokenize_vietnamese(question)
        alpha        = self._compute_adaptive_alpha(tokenized_q)

        search_results, species_text_scores = self.hybrid_search(
            question, visual_priors=visual_priors
        )

        if not search_results:
            return {
                'question': question,
                'answer': "Xin lỗi, tôi không tìm thấy thông tin cây thuốc phù hợp với câu hỏi của bạn. Vui lòng thử câu hỏi khác.",
                'relevant_plants': [],
                'search_results_count': 0,
                'context_used': "Không có thông tin liên quan được tìm thấy.",
                'processing_time': time.time() - start_time,
                'query_intent': query_intent,
                'adaptive_alpha': alpha,
                'species_text_scores': {},
            }

        context = self.build_context_for_generation(search_results)
        answer  = self.generate_answer(question, context)
        relevant_plants = sorted(list(set(res[0]['plant_name'] for res in search_results)))

        total_time = time.time() - start_time
        hvde_active = bool(visual_priors and self.species_embeddings)
        ggee_active = bool(RAGConfig.USE_GRAPH_EXPANSION and self.plant_graph)
        seg_active  = self.chunk_embeddings is not None
        print(f"⚡ HVDE-GraphRAG done in {total_time:.3f}s "
              f"(intent={query_intent}, α={alpha:.3f}, "
              f"HVDE={'on' if hvde_active else 'off'}, "
              f"GGEE={'on' if ggee_active else 'off'}, "
              f"SEG-PPR={'on' if seg_active else 'off'})")

        return {
            'question': question,
            'answer': answer,
            'relevant_plants': relevant_plants,
            'search_results_count': len(search_results),
            'context_for_llm': context,
            'processing_time': total_time,
            # Retrieval diagnostics (useful for ablation logging)
            'query_intent': query_intent,
            'adaptive_alpha': alpha,
            'hvde_active': hvde_active,
            'ggee_active': ggee_active,
            'seg_ppr_active': seg_active,
            # T→I payload — forward to ImageRetrievalSystem.retrieve_with_text_guidance()
            'species_text_scores': species_text_scores,
        }

    def clear_cache(self):
        # ... (no changes)
        self.query_cache.clear()
        print("🧹 Query cache cleared")

    def get_performance_stats(self) -> Dict[str, Any]:
        return {
            'total_chunks': len(self.plant_index) if self.plant_index else 0,
            'embedding_dimension': self.embedding_dimension,
            'faiss_index_type': type(self.faiss_index).__name__ if self.faiss_index else None,
            'cache_size': len(self.query_cache),
            'bm25_corpus_size': len(self.tokenized_corpus) if self.tokenized_corpus else 0,
            # HVDE-GraphRAG diagnostics
            'hvde_species_count': len(self.species_embeddings),
            'ggee_graph_nodes': len(self.plant_graph),
            'hvde_enabled': bool(self.species_embeddings),
            'ggee_enabled': bool(self.plant_graph) and RAGConfig.USE_GRAPH_EXPANSION,
        }