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
    # Let's query google_analytics_4_settings fields
    query = """
        SELECT
            conversion_action.id,
            conversion_action.name,
            conversion_action.type,
            conversion_action.google_analytics_4_settings.property_name
        FROM conversion_action
        WHERE conversion_action.type IN (
            'GOOGLE_ANALYTICS_4_CUSTOM',
            'GOOGLE_ANALYTICS_4_DEFAULT'
        )
    """
    try:
        response = ga_service.search(customer_id=customer_id, query=query)
        for row in response:
            action = row.conversion_action
            print(f"  ID: {action.id}")
            print(f"  Name: {action.name}")
            print(f"  Type: {action.type}")
            if hasattr(action, 'google_analytics_4_settings') and action.google_analytics_4_settings:
                print(f"    GA4 Property Name: {action.google_analytics_4_settings.property_name}")
            print("-" * 30)
    except Exception as e:
        # If the specific type enum doesn't match, let's query all without the WHERE clause
        print(f"  Filtering error, trying to fetch all actions and extract GA4 settings...")
        query_all = """
            SELECT
                conversion_action.id,
                conversion_action.name,
                conversion_action.type,
                conversion_action.google_analytics_4_settings.property_name
            FROM conversion_action
        """
        try:
            response = ga_service.search(customer_id=customer_id, query=query_all)
            for row in response:
                action = row.conversion_action
                if action.google_analytics_4_settings and action.google_analytics_4_settings.property_name:
                    print(f"  Name: {action.name}")
                    print(f"  Type: {action.type}")
                    print(f"    Raw object details:")
                    # Convert to dict or print fields
                    import proto
                    try:
                        serialized = proto.Message.to_dict(action.google_analytics_4_settings)
                        print(f"    Dict: {serialized}")
                    except Exception as ex:
                        print(f"    Attributes: {dir(action.google_analytics_4_settings)}")
                        print(f"    property_name: {action.google_analytics_4_settings.property_name}")
                    print("-" * 30)
                    break # just need one to see structure
        except Exception as e2:
            print(f"  Query error: {e2}")
