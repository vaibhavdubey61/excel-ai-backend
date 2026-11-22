import json

with open('eval_phase1_results.json', encoding='utf-8') as f:
    d = json.load(f)

print("=" * 140)
print(f"| {'Q#':<3} | {'Level':<11} | {'Subject':<32} | {'Pre':<4} | {'Post':<4} | {'TopScore':<8} | {'Mode':<9} | {'2-Sec':<6} | {'4-Gram%':<8} | {'Q-Rate':<7} | {'W-Share':<7} | {'Model':<25} | {'Latency':<8} |")
print("=" * 140)

for r in d['results']:
    q_str = f"{r.get('quote_verbatim_rate'):.1f}%" if r.get('quote_verbatim_rate') is not None else "n/a"
    w_str = f"{r.get('quoted_word_share', 0.0):.1f}%"
    print(f"| Q{r['id']:02d} | {r['level']:<11} | {r['subject'][:32]:<32} | {r['candidate_count']:<4} | {r['chunks_count']:<4} | {r['top_score']:<8.4f} | {r['retrieval_mode']:<9} | {str(r['two_section_valid']):<6} | {r['section1_overlap_pct']:<7.2f}% | {q_str:<7} | {w_str:<7} | {r['model_used']:<25} | {r['elapsed_ms']}ms |")

print("=" * 140)
print("SUMMARY METRICS:")
for k, v in d['summary'].items():
    print(f"  {k}: {v}")
