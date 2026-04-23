"""
Build a fixed, reproducible document-level test split for NER evaluation.

Strategy:
1. Download all Label Studio annotation files from GCS.
2. Count entity types per document.
3. Greedy stratified pick: guarantee rare entities (PROPERTY_USAGE,
   ZONING_RELIEF, EXPECTED_IMPACT, LOCATION_CONTEXT) each appear in at
   least one test doc, then fill remaining slots from the rest with a
   fixed seed.
4. Save selected doc filenames to package/config/fixed_test_docs.json.

Run once; re-run whenever new annotations are added.
"""
import json
import os
import random
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "package"))

from utils.gcp_storage import GCPStorage

TEST_SIZE = 6
SEED = 42
RARE_ENTITY_TYPES = [
    "ZONING_RELIEF",
    "PROPERTY_USAGE",
    "EXPECTED_IMPACT",
    "LOCATION_CONTEXT",
]
GCS_PREFIX = "development_plans/ner_training_data/"
OUTPUT_PATH = (
    Path(__file__).resolve().parent.parent
    / "package"
    / "config"
    / "fixed_test_docs.json"
)


def count_entities(annotation_json):
    """Return Counter of entity types present in one Label Studio entry."""
    counts = Counter()
    if isinstance(annotation_json, dict) and "task" in annotation_json and "result" in annotation_json:
        results = annotation_json.get("result", [])
    elif isinstance(annotation_json, list):
        results = []
        for item in annotation_json:
            if isinstance(item, dict) and "result" in item:
                results.extend(item["result"])
    else:
        return counts

    for r in results:
        labels = r.get("value", {}).get("labels", [])
        for label in labels:
            counts[label] += 1
    return counts


def main():
    gcp_project = os.environ["GCP_PROJECT"]
    bucket_name = os.environ["GCS_BUCKET_NAME"]
    storage = GCPStorage(gcp_project=gcp_project, bucket_name=bucket_name)

    files = storage.list_files(GCS_PREFIX)
    files = [f for f in files if not f.endswith("/")]
    print(f"Found {len(files)} annotation files")

    per_doc_counts = {}
    for f in files:
        blob = storage.get_blob(f)
        data = json.loads(blob.download_as_text())
        per_doc_counts[f] = count_entities(data)

    totals = Counter()
    for c in per_doc_counts.values():
        totals.update(c)
    print("Entity totals across all docs:")
    for ent, n in sorted(totals.items(), key=lambda x: -x[1]):
        print(f"  {ent}: {n}")

    # Greedy stratified pick
    rng = random.Random(SEED)
    selected = []
    remaining = list(per_doc_counts.keys())

    for rare in RARE_ENTITY_TYPES:
        candidates = [
            f for f in remaining
            if per_doc_counts[f].get(f"B-{rare}", 0) > 0
            or per_doc_counts[f].get(f"I-{rare}", 0) > 0
            or per_doc_counts[f].get(rare, 0) > 0
        ]
        if not candidates:
            print(f"  (no doc contains {rare})")
            continue
        pick = rng.choice(candidates)
        selected.append(pick)
        remaining.remove(pick)
        print(f"  picked {pick} for {rare} coverage")

    remaining_sorted = sorted(remaining)
    rng.shuffle(remaining_sorted)
    while len(selected) < TEST_SIZE and remaining_sorted:
        pick = remaining_sorted.pop()
        selected.append(pick)

    # Report the test set's entity coverage
    test_totals = Counter()
    for f in selected:
        test_totals.update(per_doc_counts[f])
    print(f"\nSelected {len(selected)} test docs:")
    for f in selected:
        print(f"  {f}: {dict(per_doc_counts[f])}")
    print("\nTest-set entity coverage:")
    for ent, n in sorted(test_totals.items(), key=lambda x: -x[1]):
        print(f"  {ent}: {n}")

    payload = {
        "seed": SEED,
        "test_doc_blobs": sorted(selected),
        "per_doc_entity_counts": {
            f: dict(per_doc_counts[f]) for f in sorted(selected)
        },
        "test_set_totals": dict(test_totals),
    }
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUTPUT_PATH, "w") as f:
        json.dump(payload, f, indent=2)
    print(f"\nWrote {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
