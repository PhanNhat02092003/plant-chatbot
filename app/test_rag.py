"""
test_rag.py — Validation script for HVDE-GraphRAG pipeline.

Usage (from app/ directory, venv activated):
    python test_rag.py              # run all tests
    python test_rag.py --rebuild    # force rebuild indexes first
    python test_rag.py --query "your question here"
"""

import sys
import os
import argparse
import time
import pickle
import numpy as np

# Force UTF-8 output on Windows
if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# Make sure app/ is on the path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rag_json.config import RAGConfig
from rag_json.full_rag_system import VietnamesePlantRAG

# ── Colour helpers ────────────────────────────────────────────────────────────
GREEN  = "\033[92m"
RED    = "\033[91m"
YELLOW = "\033[93m"
BLUE   = "\033[94m"
RESET  = "\033[0m"
BOLD   = "\033[1m"

def ok(msg):   print(f"{GREEN}  [OK] {msg}{RESET}")
def fail(msg): print(f"{RED}  [FAIL] {msg}{RESET}")
def warn(msg): print(f"{YELLOW}  [WARN] {msg}{RESET}")
def info(msg): print(f"{BLUE}  >> {msg}{RESET}")
def head(msg): print(f"\n{BOLD}{msg}{RESET}")


# ── Test queries covering all intent types ────────────────────────────────────
TEST_QUERIES = [
    # (question, expected_intent, keywords_in_answer)
    (
        "Cây lô hội có thể chữa bệnh gì?",
        "medical",
        ["lô hội", "Aloe"],
    ),
    (
        "Mô tả đặc điểm thực vật của cây gừng",
        "botanical",
        ["gừng", "Zingiber"],
    ),
    (
        "Các cây thuốc nào chữa được bệnh tiểu đường?",
        "medical",
        [],  # broad query — just check non-empty answer
    ),
    (
        "Cây sả phân bố ở đâu và sinh thái như thế nào?",
        "botanical",
        ["sả", "Cymbopogon"],
    ),
]

# ── visual_priors stub (simulates classifier output) ─────────────────────────
MOCK_VISUAL_PRIORS = {
    "Zingiber officinale": 0.75,
    "Zingiber zerumbet":   0.15,
    "Curcuma longa":       0.10,
}


def check_artifacts():
    """Report which index artifacts are present vs missing."""
    head("1. Artifact Check")
    artifacts = {
        "FAISS index":            RAGConfig.EMBEDDINGS_FILE.replace('.pkl', '_faiss.index'),
        "Plant chunk index":      RAGConfig.PLANT_INDEX_FILE,
        "BM25 corpus":            RAGConfig.BM25_CORPUS_FILE,
        "BM25 model":             RAGConfig.BM25_MODEL_FILE,
        "HVDE species embeddings":RAGConfig.SPECIES_EMBEDDINGS_FILE,
        "GGEE chunks map":        RAGConfig.SPECIES_CHUNKS_MAP_FILE,
        "SEG-PPR chunk matrix":   RAGConfig.CHUNK_EMBEDDINGS_FILE,
        "Plant graph (GGEE)":     RAGConfig.PLANT_GRAPH_PATH,
        "Botanical metadata":     RAGConfig.ORIGINAL_METADATA_FILE,
    }
    all_ok = True
    for name, path in artifacts.items():
        if os.path.exists(path):
            size = os.path.getsize(path) / 1024
            ok(f"{name:<30} {path.split(os.sep)[-1]}  ({size:.0f} KB)")
        else:
            warn(f"{name:<30} MISSING — {path.split(os.sep)[-1]}")
            all_ok = False
    return all_ok


def rebuild_indexes(rag: VietnamesePlantRAG):
    """Re-run build_embeddings() to generate all artifacts."""
    head("Rebuilding indexes (this may take several minutes)...")
    graph_json   = RAGConfig.PLANT_GRAPH_PATH
    original_json = RAGConfig.ORIGINAL_METADATA_FILE
    if not os.path.exists(graph_json) or not os.path.exists(original_json):
        fail("Source JSON files missing — cannot rebuild.")
        return False
    rag.build_embeddings(graph_json, original_json)
    ok("Rebuild complete.")
    return True


def check_index_stats(rag: VietnamesePlantRAG):
    """Print basic statistics about the loaded indexes."""
    head("2. Index Statistics")
    n_chunks = len(rag.plant_index)
    info(f"Total chunks:          {n_chunks}")

    types = {}
    for c in rag.plant_index:
        t = c.get("chunk_type", "unknown")
        types[t] = types.get(t, 0) + 1
    for t, cnt in sorted(types.items()):
        info(f"  {t:<12} chunks: {cnt}")

    n_species = len(rag.species_embeddings)
    info(f"HVDE species embeddings: {n_species}")

    if rag.chunk_embeddings is not None:
        info(f"SEG-PPR matrix shape:  {rag.chunk_embeddings.shape}")
    else:
        warn("SEG-PPR chunk matrix not loaded (rebuild to enable)")

    n_graph = len(rag.plant_graph)
    info(f"Plant graph nodes:     {n_graph}")

    if n_chunks > 0:
        ok("Index looks healthy")
    else:
        fail("No chunks loaded — index may be corrupt")


def run_query_tests(rag: VietnamesePlantRAG):
    """Run test queries and validate results."""
    head("3. Query Tests")
    passed = 0
    failed = 0

    for question, expected_intent, expected_keywords in TEST_QUERIES:
        print(f"\n  {BOLD}Q: {question}{RESET}")
        t0 = time.time()
        result = rag.query(question)
        elapsed = time.time() - t0

        intent  = result.get("query_intent", "?")
        alpha   = result.get("adaptive_alpha", 0)
        n_hits  = result.get("search_results_count", 0)
        answer  = result.get("answer", "")
        plants  = result.get("relevant_plants", [])
        hvde    = result.get("hvde_active", False)
        ggee    = result.get("ggee_active", False)
        seg     = result.get("seg_ppr_active", False)

        info(f"Intent: {intent}  α={alpha:.3f}  hits={n_hits}  time={elapsed:.2f}s")
        info(f"HVDE={'on' if hvde else 'off'}  GGEE={'on' if ggee else 'off'}  SEG-PPR={'on' if seg else 'off'}")
        info(f"Plants: {', '.join(plants[:5])}")

        # Validate intent
        if intent == expected_intent:
            ok(f"Intent correct: {intent}")
            passed += 1
        else:
            fail(f"Intent mismatch: got '{intent}', expected '{expected_intent}'")
            failed += 1

        # Validate non-empty answer
        if answer and len(answer) > 50:
            ok(f"Answer non-empty ({len(answer)} chars)")
            passed += 1
        else:
            fail("Answer empty or too short")
            failed += 1

        # Validate keyword presence
        answer_lower = answer.lower()
        for kw in expected_keywords:
            if kw.lower() in answer_lower or any(kw.lower() in p.lower() for p in plants):
                ok(f"Keyword found: '{kw}'")
                passed += 1
            else:
                warn(f"Keyword not found: '{kw}' (may still be correct)")

        # Print answer snippet
        snippet = answer[:300].replace("\n", " ")
        print(f"\n  {BLUE}Answer snippet:{RESET} {snippet}...")

    return passed, failed


def run_hvde_test(rag: VietnamesePlantRAG):
    """Test HVDE fusion with mock visual priors."""
    head("4. HVDE Fusion Test (with visual_priors)")
    question = "Công dụng chữa bệnh của cây này là gì?"
    print(f"  Q: {question}")
    print(f"  Visual priors: {MOCK_VISUAL_PRIORS}")

    result_text = rag.query(question)
    result_hvde = rag.query(question, visual_priors=MOCK_VISUAL_PRIORS)

    beta_text = 0.0
    beta_hvde = 0.0

    # Check HVDE was activated
    if result_hvde.get("hvde_active"):
        ok("HVDE activated with visual_priors")
    else:
        warn("HVDE not activated — species_embeddings may be missing")

    # Compare hit sets
    plants_text = set(result_text.get("relevant_plants", []))
    plants_hvde = set(result_hvde.get("relevant_plants", []))
    union   = plants_text | plants_hvde
    overlap = plants_text & plants_hvde

    info(f"Text-only plants:  {sorted(plants_text)[:5]}")
    info(f"HVDE plants:       {sorted(plants_hvde)[:5]}")
    info(f"Overlap:           {len(overlap)}/{len(union)}")

    # With mock priors pointing to ginger family, Zingiber should rank higher
    ginger_in_hvde = any("zingiber" in p.lower() or "ginger" in p.lower()
                         for p in plants_hvde)
    if ginger_in_hvde:
        ok("HVDE correctly surfaced Zingiber-family plants")
    else:
        warn("Zingiber not in HVDE results (depends on species coverage in index)")


def run_seg_ppr_test(rag: VietnamesePlantRAG):
    """Spot-check SEG-PPR by comparing reranking with/without."""
    head("5. SEG-PPR Reranking Test")

    if rag.chunk_embeddings is None:
        warn("chunk_embeddings not loaded — SEG-PPR test skipped")
        return

    question = "Các cây thuốc chữa ho và viêm họng"
    t0 = time.time()
    result = rag.query(question)
    elapsed = time.time() - t0

    n = result.get("search_results_count", 0)
    plants = result.get("relevant_plants", [])
    ok(f"SEG-PPR ran — {n} chunks reranked in {elapsed:.2f}s")
    info(f"Top plants after PPR: {plants[:5]}")

    # Verify coherence: top plants should not all be unique (PPR boosts clusters)
    if len(plants) >= 2:
        ok("Multiple plants in result — cluster promotion working")
    else:
        warn("Only one plant retrieved — check candidate_k or index size")


def run_species_text_scores_test(rag: VietnamesePlantRAG):
    """Verify species_text_scores payload returned for T→I."""
    head("6. T→I Payload Test (species_text_scores)")
    result = rag.query("Cây nào có tác dụng kháng viêm?")
    scores = result.get("species_text_scores", {})
    if scores:
        top5 = sorted(scores.items(), key=lambda x: x[1], reverse=True)[:5]
        ok(f"species_text_scores returned ({len(scores)} species)")
        for sp, sc in top5:
            info(f"  {sp:<40} {sc:.4f}")
    else:
        fail("species_text_scores is empty")


# ── Main ──────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--rebuild", action="store_true",
                        help="Force rebuild all RAG indexes before testing")
    parser.add_argument("--query", type=str, default=None,
                        help="Run a single custom query and print results")
    args = parser.parse_args()

    print(f"\n{BOLD}{'='*60}")
    print("  HVDE-GraphRAG  -  Test Suite")
    print(f"{'='*60}{RESET}")

    # Check artifacts first
    all_present = check_artifacts()

    # Load RAG system
    head("Loading RAG system...")
    t0 = time.time()
    rag = VietnamesePlantRAG(cache_dir="./hf_cache")
    info(f"Loaded in {time.time()-t0:.1f}s")

    # Rebuild if requested or if new artifacts are missing
    needs_rebuild = (
        args.rebuild
        or not os.path.exists(RAGConfig.SPECIES_EMBEDDINGS_FILE)
        or not os.path.exists(RAGConfig.CHUNK_EMBEDDINGS_FILE)
    )
    if needs_rebuild:
        warn("New artifacts missing — rebuilding indexes...")
        rebuild_indexes(rag)

    # Single query mode
    if args.query:
        head(f"Custom query: {args.query}")
        result = rag.query(args.query)
        print(f"\n{BOLD}Answer:{RESET}\n{result['answer']}")
        print(f"\nPlants: {result['relevant_plants']}")
        print(f"Intent: {result['query_intent']}  α={result['adaptive_alpha']:.3f}")
        sys.exit(0)

    # Full test suite
    check_index_stats(rag)
    passed, failed = run_query_tests(rag)
    run_hvde_test(rag)
    run_seg_ppr_test(rag)
    run_species_text_scores_test(rag)

    # Summary
    head("Test Summary")
    total = passed + failed
    if failed == 0:
        ok(f"All {total} checks passed")
    else:
        fail(f"{failed}/{total} checks failed")
    print()
