import os
from dotenv import load_dotenv
from google.ads.googleads.client import GoogleAdsClient

load_dotenv()

credentials = {
    "developer_token": os.environ.get("GOOGLE_ADS_DEVELOPER_TOKEN"),
    "client_id": os.environ.get("GOOGLE_ADS_CLIENT_ID"),
    "client_secret": os.environ.get("GOOGLE_ADS_CLIENT_SECRET"),
    "refresh_token": os.environ.get("GOOGLE_ADS_REFRESH_TOKEN"),
    "use_proto_plus": True
}

client = GoogleAdsClient.load_from_dict(credentials)
ga_service = client.get_service("GoogleAdsService")

customer_ids = ["1350904384", "4951669237", "2168461549"]

for customer_id in customer_ids:
    print(f"\nChecking Customer ID: {customer_id}")
    query = """
        SELECT
            ad_group_ad.ad.final_urls,
            campaign.name
        FROM ad_group_ad
        WHERE campaign.status = 'ENABLED'
          AND ad_group_ad.status = 'ENABLED'
    """
    try:
        response = ga_service.search(customer_id=customer_id, query=query)
        domains = set()
        for row in response:
            final_urls = row.ad_group_ad.ad.final_urls
            if final_urls:
                for url in final_urls:
                    # extract domain
                    from urllib.parse import urlparse
                    parsed = urlparse(url)
                    domains.add(parsed.netloc)
        if domains:
            print(f"  Domains found: {list(domains)}")
        else:
            print("  No domains found.")
    except Exception as e:
        print(f"  Error querying: {e}")
