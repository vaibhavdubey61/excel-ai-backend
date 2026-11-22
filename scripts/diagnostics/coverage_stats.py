import json
from collections import defaultdict

with open('cloud_catalog.json', 'r', encoding='utf-8') as f:
    cat = json.load(f)

ns_stats = defaultdict(lambda: {
    'total_files': 0, 'total_pages': 0, 'total_chunks': 0,
    'toc_files': 0, 'toc_pages': 0, 'toc_chunks': 0
})

for x in cat:
    lvl = (x.get('level') or 'unknown').lower()
    ns = f'ca-{lvl}' if lvl in ['foundation', 'inter', 'final'] else 'unclassified'
    name = (x.get('doc_name') or '').lower()
    ch = (x.get('chapter') or '').lower()
    is_toc = ('-ip' in name or 'index' in name or 'preface' in name or 'initial pages' in ch or 'preface' in ch or 'index' in ch)
    
    pages = x.get('pages', 0) or 0
    chunks = x.get('chunks', 0) or 0
    
    ns_stats[ns]['total_files'] += 1
    ns_stats[ns]['total_pages'] += pages
    ns_stats[ns]['total_chunks'] += chunks
    if is_toc:
        ns_stats[ns]['toc_files'] += 1
        ns_stats[ns]['toc_pages'] += pages
        ns_stats[ns]['toc_chunks'] += chunks

print('| Pinecone Namespace | Total Files | Content Files | TOC Files | Total Pages | Content Pages | TOC Pages | TOC Chunk Count | % Chunks That Are TOC |')
print('|---|---|---|---|---|---|---|---|---|')
for ns, s in sorted(ns_stats.items()):
    content_files = s['total_files'] - s['toc_files']
    content_pages = s['total_pages'] - s['toc_pages']
    total_c = s['total_chunks']
    toc_c = s['toc_chunks']
    pct = (toc_c / total_c * 100) if total_c > 0 else 0
    tf = s['total_files']
    toc_f = s['toc_files']
    tp = s['total_pages']
    top = s['toc_pages']
    print(f"| `{ns}` | {tf} | {content_files} | {toc_f} | {tp} | {content_pages} | {top} | {toc_c} | {pct:.1f}% |")
