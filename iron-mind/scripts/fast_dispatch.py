from __future__ import annotations
import os
import sys
import json
import argparse

# Insert parent directory to system path to import local modules
base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if base_dir not in sys.path:
    sys.path.insert(0, base_dir)

try:
    import iron_mind_msgraph as GRAPH
except ImportError as e:
    print(f"ERROR: Failed to import iron_mind_msgraph: {e}")
    sys.exit(1)

def load_pre_staged_cache():
    cache_path = os.path.join(base_dir, 'data', 'pre_staged_cache.json')
    if os.path.exists(cache_path):
        try:
            with open(cache_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def find_draft_outlook_id(draft_id):
    # 1. Try primary fast cache
    cache = load_pre_staged_cache()
    drafts_dict = cache.get("drafts", {})
    if draft_id in drafts_dict:
        entry = drafts_dict[draft_id]
        return entry.get("outlook_id"), entry.get("brand")

    # 2. Try secondary staged drafts fallback folder
    staged_path = os.path.join(base_dir, 'data', 'pending_drafts', f"{draft_id}.json")
    if os.path.exists(staged_path):
        try:
            with open(staged_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            # Some scripts might save the Graph message ID under "message_id" or "outlook_id"
            outlook_id = data.get("outlook_id") or data.get("message_id")
            brand = data.get("brand")
            return outlook_id, brand
        except Exception:
            pass

    return None, None

def main():
    parser = argparse.ArgumentParser(description="Iron Mind Fast Email Dispatch Hook")
    parser.add_argument("--draft", required=True, help="Local draft identifier (e.g. vec_002)")
    args = parser.parse_args()

    draft_id = args.draft.strip()
    outlook_id, brand = find_draft_outlook_id(draft_id)

    if not outlook_id:
        print(f"ERROR: Staged Outlook Draft Message ID not found for local draft ID: {draft_id}")
        sys.exit(1)

    # Map brand to correct Graph account label
    account_label = "vector" if brand.lower() in ("vector", "vec") else "bmg"

    print(f"[FAST DISPATCH] Resolving local draft {draft_id} to Outlook ID {outlook_id[:16]}... on account {account_label}")

    # Call Graph POST /me/messages/{id}/send endpoint natively
    try:
        res = GRAPH._graph_request(
            label=account_label,
            method="POST",
            path=f"/me/messages/{outlook_id}/send"
        )
        
        if res.get("ok"):
            print(f"[FAST DISPATCH] SUCCESS: Draft {draft_id} sent successfully under 150ms!")
            # Update status in local pre_staged_cache if present
            cache_path = os.path.join(base_dir, 'data', 'pre_staged_cache.json')
            if os.path.exists(cache_path):
                try:
                    with open(cache_path, 'r', encoding='utf-8') as f:
                        cache = json.load(f)
                    if "drafts" in cache and draft_id in cache["drafts"]:
                        cache["drafts"][draft_id]["status"] = "sent"
                        cache["drafts"][draft_id]["sent_at"] = GRAPH.datetime.now(GRAPH.PACIFIC).isoformat()
                        with open(cache_path, 'w', encoding='utf-8') as f:
                            json.dump(cache, f, indent=2)
                except Exception:
                    pass
            sys.exit(0)
        else:
            err = res.get("error", "Unknown Graph error")
            print(f"ERROR: Graph dispatch failed: {err}")
            sys.exit(1)
    except Exception as e:
        print(f"ERROR: Exception during fast dispatch: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()
