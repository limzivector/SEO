from __future__ import annotations
import os
import sys
import json
import sqlite3
import urllib.parse

# Ensure base directory is in sys.path
base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if base_dir not in sys.path:
    sys.path.insert(0, base_dir)

import iron_mind_msgraph as msgraph

# Database and Delta state file paths
DB_PATH = os.path.join(base_dir, "data", "sent_email_history.db")
STATE_PATH = os.path.join(base_dir, "data", "delta_token.json")
GRAPH_BASE = "https://graph.microsoft.com/v1.0"

def init_db():
    """Initialize SQLite database schema."""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sent_emails (
            id TEXT PRIMARY KEY,
            recipient_email TEXT,
            subject TEXT,
            sent_datetime TEXT,
            body TEXT,
            brand TEXT
        )
    """)
    conn.commit()
    return conn

def load_delta_link(account: str) -> str:
    """Load delta link for the given account from local state."""
    if not os.path.exists(STATE_PATH):
        return None
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            state = json.load(f)
        return state.get(account)
    except Exception as e:
        print(f"[WARN] Failed to load delta link: {e}")
        return None

def save_delta_link(account: str, delta_link: str):
    """Save delta link for the given account to local state."""
    state = {}
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                state = json.load(f)
        except Exception:
            pass
    state[account] = delta_link
    try:
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"[WARN] Failed to save delta link: {e}")

def infer_brand_from_text(subject: str, body: str, default_brand: str) -> str:
    """Infer brand short code from subject and body."""
    text = f"{subject or ''} {body or ''}".lower()
    if "bmg" in text:
        return "BMG"
    elif "stucco" in text or "sc-" in text or "stu" in text:
        return "STU"
    else:
        return default_brand

def sync_account(account: str, default_brand: str):
    """Sync sent items folder for a single MS Graph account."""
    print(f"\n--- Syncing MS Graph Account: '{account}' (Default Brand: {default_brand}) ---")
    conn = init_db()
    cursor = conn.cursor()

    # Step 1: Resolve the request path (stateful delta or base path)
    delta_link = load_delta_link(account)
    path = None
    query = None

    if delta_link:
        print(f"[SYNC] Found existing delta token link.")
        if delta_link.startswith(GRAPH_BASE):
            path = delta_link[len(GRAPH_BASE):]
        else:
            path = delta_link
    else:
        print(f"[SYNC] No delta token link found. Initiating full sync path.")
        path = "/me/mailFolders/sentitems/messages/delta"
        # Request key properties only to keep payload small
        query = {
            "$select": "id,subject,sentDateTime,toRecipients,body",
            "$top": "50"
        }

    # Step 2: Loop through pages of messages
    pages_processed = 0
    records_synced = 0
    records_deleted = 0
    next_link = None
    final_delta_link = None

    while path:
        print(f"[SYNC] Requesting page {pages_processed + 1}...")
        r = msgraph._graph_request(account, "GET", path, query=query)
        
        # Handle expired delta tokens gracefully (HTTP 410 Gone)
        if not r.get("ok"):
            error_msg = r.get("error", "")
            if "delta token" in error_msg.lower() or "gone" in error_msg.lower():
                print(f"[SYNC] Delta token expired or invalid. Falling back to full sync...")
                save_delta_link(account, None)
                # Restart full sync
                path = "/me/mailFolders/sentitems/messages/delta"
                query = {
                    "$select": "id,subject,sentDateTime,toRecipients,body",
                    "$top": "50"
                }
                pages_processed = 0
                records_synced = 0
                records_deleted = 0
                continue
            else:
                print(f"[SYNC] ERROR: MS Graph query failed: {error_msg}")
                break

        data = r.get("data", {})
        messages = data.get("value", [])
        print(f"[SYNC] Page {pages_processed + 1} returned {len(messages)} items.")

        # Process page items
        for msg in messages:
            msg_id = msg.get("id")
            if not msg_id:
                continue

            # Handle deleted messages
            if "@removed" in msg:
                cursor.execute("DELETE FROM sent_emails WHERE id = ?", (msg_id,))
                records_deleted += 1
                continue

            # Extract recipients
            recipients = []
            for recipient in msg.get("toRecipients", []):
                email_addr = recipient.get("emailAddress", {})
                addr = email_addr.get("address")
                if addr:
                    recipients.append(addr)
            recipient_email = ", ".join(recipients)

            # Extract subject, sentDateTime, and body content
            subject = msg.get("subject", "")
            sent_datetime = msg.get("sentDateTime", "")
            body_content = msg.get("body", {}).get("content", "")

            # Infer brand (e.g. STU emails sent from VEC account)
            brand = infer_brand_from_text(subject, body_content, default_brand)

            # Upsert into SQLite
            cursor.execute("""
                INSERT INTO sent_emails (id, recipient_email, subject, sent_datetime, body, brand)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    recipient_email=excluded.recipient_email,
                    subject=excluded.subject,
                    sent_datetime=excluded.sent_datetime,
                    body=excluded.body,
                    brand=excluded.brand
            """, (msg_id, recipient_email, subject, sent_datetime, body_content, brand))
            records_synced += 1

        conn.commit()
        pages_processed += 1

        # Check for nextLink or deltaLink
        next_link = data.get("@odata.nextLink")
        final_delta_link = data.get("@odata.deltaLink")

        if next_link:
            # Set up for next page request (query is already embedded in nextLink)
            query = None
            if next_link.startswith(GRAPH_BASE):
                path = next_link[len(GRAPH_BASE):]
            else:
                path = next_link
        else:
            path = None

    conn.close()
    print(f"[SYNC] Completed. Pages: {pages_processed}, Upserted: {records_synced}, Deleted: {records_deleted}")

    if final_delta_link:
        print(f"[SYNC] Storing new delta link token.")
        save_delta_link(account, final_delta_link)

def run():
    print("==========================================")
    print("      STATEFUL OUTLOOK SENT ITEMS SYNC    ")
    print("==========================================")
    
    # Sync 'vector' account (maps to VEC/STU brands)
    try:
        sync_account("vector", "VEC")
    except Exception as e:
        print(f"[FATAL] Sync failed for 'vector' account: {e}")

    # Sync 'bmg' account (maps to BMG brand)
    try:
        sync_account("bmg", "BMG")
    except Exception as e:
        print(f"[FATAL] Sync failed for 'bmg' account: {e}")

    print("\n==========================================")
    print("              SYNC COMPLETED              ")
    print("==========================================")

if __name__ == "__main__":
    run()
