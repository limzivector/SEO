import os
import sys
import re
from dotenv import load_dotenv
from google.ads.googleads.client import GoogleAdsClient

# Load env variables
load_dotenv()

# ==================================================================
# UPGRADED B2B / B2C KEYWORD LISTS (Matching your script rules)
# ==================================================================

# A search term MUST contain at least one of these to be B2B
B2B_REQUIRED = [
    'commercial', 'business', 'corporate', 'cubicle', 'cubicles',
    'office', 'warehouse', 'industrial', 'company', 'enterprise',
    'firm', 'organization', 'headquarters', 'hq', 'building',
    'suite', 'floor', 'tenant', 'lease', 'relocat'
]

# Instant-block: obvious B2C residential audience (enforced with word-boundaries)
BLOCK_ALWAYS = [
    'residential', 'house', 'home', 'apartment', 'condo', 'townhouse', 'townhome',
    'family', 'personal', 'studio apartment', 'bedroom', 'dorm', 'duplex', 'villa', 'estate',
    'sofa', 'couch', 'bed', 'mattress', 'refrigerator', 'fridge', 'washer', 'dryer', 'piano',
    'pool table', 'dresser', 'dining table', 'van', 'pickup', 'u-haul', 'uhaul', 'budget truck',
    'penske', '2 bedroom', '3 bedroom', '1 bedroom', 'self storage', 'storage unit', 'pod',
    'diy', 'tutorial', 'youtube', 'how to', 'reddit',
    'salary', 'job', 'hiring', 'career', 'glassdoor',
    'free', 'cheap', 'craigslist', 'man with a van', 'two men and a truck',
    'ikea', 'wayfair', 'amazon', 'walmart', 'target', 'home depot', 'lowes'
]

# Vector territory — block from BMG to avoid overlap
VECTOR_OVERLAP = [
    'furniture', 'install', 'cubicle', 'partition', 'workstation',
    'desk', 'chair', 'panel', 'modular', 'disassembl', 'reassembl',
    'reconfigur', 'decommission', 'liquidat', 'surplus'
]

# ==================================================================
# AUDITOR LOGIC
# ==================================================================

def contains_substring(text, substrings):
    text_lower = text.lower()
    for sub in substrings:
        if sub in text_lower:
            return True, sub
    return False, None

def contains_exact_word(text, words_list):
    text_lower = text.lower()
    for word in words_list:
        # Match exact word with word boundaries, optional 's' at the end
        pattern = r'\b' + re.escape(word) + r's?\b'
        if re.search(pattern, text_lower):
            return True, word
    return False, None

def run_campaign_audit(client, customer_id, campaign_filter):
    ga_service = client.get_service("GoogleAdsService")
    
    print("=" * 70)
    print(f"             B2B AUDIT REPORT FOR: '{campaign_filter}'")
    print(f"             CUSTOMER ACCOUNT: {customer_id}")
    print("=" * 70)
    
    # ------------------------------------------------------------------
    # 1. Fetch Search Terms
    # ------------------------------------------------------------------
    print("\n[1/2] Fetching search terms for last 30 days...")
    query = """
        SELECT
            campaign.name,
            ad_group.name,
            search_term_view.search_term,
            metrics.clicks,
            metrics.impressions,
            metrics.cost_micros,
            metrics.conversions
        FROM search_term_view
        WHERE segments.date DURING LAST_30_DAYS
          AND campaign.status = 'ENABLED'
          AND ad_group.status = 'ENABLED'
    """
    
    search_request = client.get_type("SearchGoogleAdsRequest")
    search_request.customer_id = str(customer_id)
    search_request.query = query
    
    try:
        response = ga_service.search(request=search_request)
    except Exception as e:
        print(f"Error fetching search terms: {e}")
        return

    blocked_count = 0
    non_b2b_count = 0
    vector_overlap_count = 0
    
    print("\n[+] SCANNING SEARCH TERMS FOR IRRELEVANT TRAFFIC:")
    print("-" * 70)
    
    for row in response:
        campaign_name = row.campaign.name
        if campaign_filter.lower() not in campaign_name.lower():
            continue
            
        search_term = row.search_term_view.search_term
        clicks = row.metrics.clicks
        cost = float(row.metrics.cost_micros) / 1000000.0
        conversions = row.metrics.conversions
        
        # Don't check converting ones
        if conversions > 0:
            continue
            
        # Match B2C residential list
        is_blocked, match_word = contains_exact_word(search_term, BLOCK_ALWAYS)
        if is_blocked:
            print(f"[-] NEGATIVE [B2C BLOCK]: '{search_term}' (matched word: '{match_word}')")
            print(f"   ↳ Campaign: {campaign_name} | Clicks: {clicks} | Cost: ${cost:.2f}")
            blocked_count += 1
            continue
            
        # Match Vector overlap (only if BMG)
        if "business moving" in campaign_filter.lower() or "office move" in campaign_filter.lower():
            is_vector, match_word = contains_substring(search_term, VECTOR_OVERLAP)
            if is_vector:
                print(f"[-] NEGATIVE [VECTOR OVERLAP]: '{search_term}' (matched: '{match_word}')")
                print(f"   ↳ Campaign: {campaign_name} | Clicks: {clicks} | Cost: ${cost:.2f}")
                vector_overlap_count += 1
                continue
                
        # Enforce strict B2B Required intent
        has_b2b, _ = contains_substring(search_term, B2B_REQUIRED)
        if not has_b2b:
            print(f"[!] NEGATIVE [NO B2B INTENT]: '{search_term}' (lacks B2B keyword)")
            print(f"   ↳ Campaign: {campaign_name} | Clicks: {clicks} | Cost: ${cost:.2f}")
            non_b2b_count += 1
            continue

    print("-" * 70)
    print(f"Search Terms Audit Complete! Found:")
    print(f"  - {blocked_count} terms matching B2C blocks")
    print(f"  - {vector_overlap_count} terms overlapping with Vector services")
    print(f"  - {non_b2b_count} terms with absolutely NO B2B moving intent")
    
    # ------------------------------------------------------------------
    # 2. Fetch Active Keywords
    # ------------------------------------------------------------------
    print("\n[2/2] Fetching active keywords...")
    kw_query = """
        SELECT
            campaign.name,
            ad_group.name,
            ad_group_criterion.keyword.text,
            ad_group_criterion.keyword.match_type
        FROM ad_group_criterion
        WHERE ad_group_criterion.type = 'KEYWORD'
          AND ad_group_criterion.status = 'ENABLED'
          AND campaign.status = 'ENABLED'
          AND ad_group.status = 'ENABLED'
    """
    
    kw_request = client.get_type("SearchGoogleAdsRequest")
    kw_request.customer_id = str(customer_id)
    kw_request.query = kw_query
    
    try:
        kw_response = ga_service.search(request=kw_request)
    except Exception as e:
        print(f"Error fetching keywords: {e}")
        return

    kw_blocked_count = 0
    kw_non_b2b_count = 0
    kw_vector_overlap_count = 0
    
    print("\n[+] SCANNING ACTIVE KEYWORDS FOR B2B/B2C ISSUES:")
    print("-" * 70)
    
    for row in kw_response:
        campaign_name = row.campaign.name
        if campaign_filter.lower() not in campaign_name.lower():
            continue
            
        kw_text = row.ad_group_criterion.keyword.text
            
        # Match B2C residential list
        is_blocked, match_word = contains_exact_word(kw_text, BLOCK_ALWAYS)
        if is_blocked:
            print(f"[-] KEYWORD [B2C BLOCK]: '{kw_text}' (matched: '{match_word}')")
            print(f"   ↳ Campaign: {campaign_name} | Ad Group: {row.ad_group.name}")
            kw_blocked_count += 1
            continue
            
        # Match Vector overlap (only if BMG)
        if "business moving" in campaign_filter.lower() or "office move" in campaign_filter.lower():
            is_vector, match_word = contains_substring(kw_text, VECTOR_OVERLAP)
            if is_vector:
                print(f"[-] KEYWORD [VECTOR OVERLAP]: '{kw_text}' (matched: '{match_word}')")
                print(f"   ↳ Campaign: {campaign_name} | Ad Group: {row.ad_group.name}")
                kw_vector_overlap_count += 1
                continue
                
        # Enforce strict B2B Required intent
        has_b2b, _ = contains_substring(kw_text, B2B_REQUIRED)
        if not has_b2b:
            print(f"[!] KEYWORD [NO B2B INTENT]: '{kw_text}' (lacks B2B keyword)")
            print(f"   ↳ Campaign: {campaign_name} | Ad Group: {row.ad_group.name}")
            kw_non_b2b_count += 1
            continue

    print("-" * 70)
    print(f"Keywords Audit Complete! Found:")
    print(f"  - {kw_blocked_count} active keywords matching B2C blocks")
    print(f"  - {kw_vector_overlap_count} active keywords overlapping with Vector services")
    print(f"  - {kw_non_b2b_count} active keywords with absolutely NO B2B moving intent")
    print("=" * 70)

def main():
    # Setup client from dict credentials
    credentials = {
        "developer_token": os.environ.get("GOOGLE_ADS_DEVELOPER_TOKEN"),
        "client_id": os.environ.get("GOOGLE_ADS_CLIENT_ID"),
        "client_secret": os.environ.get("GOOGLE_ADS_CLIENT_SECRET"),
        "refresh_token": os.environ.get("GOOGLE_ADS_REFRESH_TOKEN"),
        "use_proto_plus": True
    }
    
    if not all(credentials.values()):
        print("Error: Missing credentials in your .env file!")
        sys.exit(1)
        
    client = GoogleAdsClient.load_from_dict(credentials)
    
    # Target your active account
    customer_id = "4951669237"
    
    print("\nAuditing active B2B campaigns to identify B2C residential leakages...")
    
    print("\n--- RUNNING BMG AUDIT ---")
    run_campaign_audit(client, customer_id, "Save $$$ on Your Office Move")
    
    print("\n--- RUNNING VECTOR AUDIT ---")
    run_campaign_audit(client, customer_id, "Structured Cabling")

if __name__ == "__main__":
    main()
