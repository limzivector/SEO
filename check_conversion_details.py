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
            conversion_action.category,
            conversion_action.firebase_settings.property_id,
            conversion_action.firebase_settings.project_id,
            conversion_action.third_party_app_analytics_settings.event_name,
            conversion_action.third_party_app_analytics_settings.provider_name
        FROM conversion_action
    """
    try:
        response = ga_service.search(customer_id=customer_id, query=query)
        for row in response:
            action = row.conversion_action
            print(f"  ID: {action.id}")
            print(f"  Name: {action.name}")
            print(f"  Type: {action.type}")
            print(f"  Category: {action.category}")
            if hasattr(action, 'firebase_settings') and action.firebase_settings:
                print(f"    Firebase Property ID: {action.firebase_settings.property_id}")
                print(f"    Firebase Project ID: {action.firebase_settings.project_id}")
            if hasattr(action, 'third_party_app_analytics_settings') and action.third_party_app_analytics_settings:
                print(f"    Third Party Event Name: {action.third_party_app_analytics_settings.event_name}")
                print(f"    Third Party Provider Name: {action.third_party_app_analytics_settings.provider_name}")
            print("-" * 30)
    except Exception as e:
        print(f"  Error: {e}")
