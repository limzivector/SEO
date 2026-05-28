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

customer_ids = ["4951669237"]

for customer_id in customer_ids:
    print(f"\nChecking Customer ID: {customer_id}")
    query = """
        SELECT
            conversion_action.id,
            conversion_action.name,
            conversion_action.type,
            conversion_action.status,
            conversion_action.owner_customer,
            conversion_action.primary_for_goal,
            conversion_action.tag_snippets
        FROM conversion_action
    """
    try:
        response = ga_service.search(customer_id=customer_id, query=query)
        for row in response:
            action = row.conversion_action
            print(f"  ID: {action.id}")
            print(f"  Name: {action.name}")
            print(f"  Type: {action.type}")
            print(f"  Status: {action.status}")
            if action.tag_snippets:
                for snippet in action.tag_snippets:
                    print(f"    Tag Snippet Global Site Tag: {snippet.global_site_tag}")
                    print(f"    Tag Snippet Event Schema: {snippet.event_snippet}")
            print("-" * 30)
    except Exception as e:
        print(f"  Error: {e}")
