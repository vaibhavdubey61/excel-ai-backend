import time
import os
from flashrank import Ranker, RerankRequest

# 18 realistic passages simulating a full Pinecone+FTS candidate pool
passages = [
    {"id": 1, "text": "Under Section 68 of the Companies Act, 2013, a company may purchase its own shares out of free reserves, securities premium account, or proceeds of issue of any shares or other specified securities."},
    {"id": 2, "text": "Section 68(2) specifies that no company shall purchase its own shares unless the buy-back is authorized by its articles and a special resolution has been passed at a general meeting."},
    {"id": 3, "text": "Section 68 proviso states that nothing in clause (b) shall apply where the buy-back is ten per cent or less of the total paid-up equity capital and free reserves of the company and such buy-back has been authorized by the Board by means of a resolution passed at its meeting."},
    {"id": 4, "text": "Section 69 provides for transfer of a sum equal to the nominal value of shares purchased to Capital Redemption Reserve Account where shares are bought back out of free reserves or securities premium."},
    {"id": 5, "text": "Section 70 places prohibition for buy-back in certain circumstances including default in repayment of deposits, interest thereon, redemption of debentures or preference shares."},
    {"id": 6, "text": "Section 7 of the CGST Act defines supply to include all forms of supply of goods or services made or agreed to be made for a consideration by a person in the course or furtherance of business."},
    {"id": 7, "text": "Section 7(1)(c) of the CGST Act covers activities specified in Schedule I, made or agreed to be made without a consideration."},
    {"id": 8, "text": "Section 115BAC of the Income-tax Act, 1961 provides a default concessional tax regime for individuals, Hindu undivided families and other persons."},
    {"id": 9, "text": "Rebate under Section 87A provides relief up to Rs. 25,000 for total income up to Rs. 7,00,000 under the default tax regime under Section 115BAC."},
    {"id": 10, "text": "Standard cost: SQ = 500 kg @ Rs. 20/kg. Actual: AQ = 480 kg @ Rs. 22/kg. Material cost variance is calculate as (SQ * SP) - (AQ * AP)."},
    {"id": 11, "text": "Section 135 of the Companies Act, 2013 provides that every company having net worth of rupees five hundred crore or more, or turnover of rupees one thousand crore or more or a net profit of rupees five crore or more shall constitute a CSR Committee."},
    {"id": 12, "text": "Section 44AD of the Income-tax Act, 1961 contains special provision for computing profits and gains of business on presumptive basis at 8% or 6% of turnover."},
    {"id": 13, "text": "Ind AS 109 Financial Instruments requires classification of financial assets into Amortized Cost, Fair Value through Other Comprehensive Income (FVTOCI), or Fair Value through Profit or Loss (FVTPL)."},
    {"id": 14, "text": "Section 92C of the Income-tax Act specifies methods for determination of Arm's Length Price including Comparable Uncontrolled Price method, Resale Price method, and Cost Plus method."},
    {"id": 15, "text": "The weather today across northern and western India is expected to remain mild and sunny."},
    {"id": 16, "text": "India won the 1983 Cricket World Cup by defeating West Indies at Lord's under the captaincy of Kapil Dev."},
    {"id": 17, "text": "The Indian Premier League is an annual Twenty20 cricket tournament held in India."},
    {"id": 18, "text": "Butter chicken and paneer butter masala are two popular North Indian dishes prepared with tomato gravy and dairy cream."}
]

queries = [
    "What are the sources of buy-back of shares under Section 68?",
    "Explain what constitutes supply under Section 7 of CGST Act.",
    "Explain the default concessional tax rates and rebate under Section 115BAC",
    "Explain the statutory requirements for Corporate Social Responsibility under Section 135",
    "What is the presumptive taxation scheme for eligible businesses under Section 44AD?"
]

print("=" * 80)
print("  FLASHRANK MODEL BENCHMARK: TinyBERT vs MiniLM (18 Candidates, max_length=512)")
print("=" * 80)

for model_name in ["ms-marco-TinyBERT-L-2-v2", "ms-marco-MiniLM-L-12-v2"]:
    try:
        print(f"\n--- Model: {model_name} ---")
        t0 = time.time()
        ranker = Ranker(model_name=model_name, max_length=512, cache_dir=os.path.join(os.path.expanduser("~"), ".cache", "flashrank"))
        load_ms = round((time.time() - t0) * 1000, 1)
        print(f"Loaded / downloaded in {load_ms}ms")

        # Warmup pass
        ranker.rerank(RerankRequest(query="warmup query", passages=passages[:3]))

        # Run 5 queries across all 18 candidates
        latencies = []
        for idx, q in enumerate(queries, 1):
            req = RerankRequest(query=q, passages=passages)
            t1 = time.time()
            results = ranker.rerank(req)
            elapsed_ms = round((time.time() - t1) * 1000, 1)
            latencies.append(elapsed_ms)
            top = results[0]
            scores = [f"id{r['id']}={r['score']:.4f}" for r in results[:3]]
            print(f"  Q{idx}: '{q[:45]}...' -> {elapsed_ms}ms | Top: id={top['id']} (score={top['score']:.4f}) | Top3: {', '.join(scores)}")

        avg_lat = round(sum(latencies) / len(latencies), 1)
        print(f"  ==> Warm 18-Candidate Average Latency: {avg_lat}ms")
    except Exception as e:
        print(f"Model {model_name} error: {e}")
