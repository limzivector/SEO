import os
from dotenv import load_dotenv
from google.ads.googleads.client import GoogleAdsClient

# Load env variables from .env
load_dotenv()

# Verify credentials are set
required_vars = [
    "GOOGLE_ADS_DEVELOPER_TOKEN",
    "GOOGLE_ADS_CLIENT_ID",
    "GOOGLE_ADS_CLIENT_SECRET",
    "GOOGLE_ADS_REFRESH_TOKEN"
]

missing = [var for var in required_vars if not os.environ.get(var)]
if missing:
    print(f"Error: Missing environment variables in .env: {', '.join(missing)}")
    exit(1)

try:
    print("Initializing Google Ads client...")
    
    # Configure client from .env values
    credentials = {
        "developer_token": os.environ.get("GOOGLE_ADS_DEVELOPER_TOKEN"),
        "client_id": os.environ.get("GOOGLE_ADS_CLIENT_ID"),
        "client_secret": os.environ.get("GOOGLE_ADS_CLIENT_SECRET"),
        "refresh_token": os.environ.get("GOOGLE_ADS_REFRESH_TOKEN"),
        "use_proto_plus": True
    }
    
    client = GoogleAdsClient.load_from_dict(credentials)
    
    # Fetch customer accounts
    print("Fetching accessible Google Ads accounts...")
    customer_service = client.get_service("CustomerService")
    accessible_customers = customer_service.list_accessible_customers()
    
    resource_names = accessible_customers.resource_names
    if not resource_names:
        print("\n[SUCCESS] Connected to Google Ads API successfully!")
        print("[WARNING] No Google Ads accounts were found linked to these credentials.")
    else:
        print("\n[SUCCESS] Connected to Google Ads API successfully!")
        print("\nAccessible Customer Accounts:")
        print("-" * 50)
        for resource_name in resource_names:
            customer_id = resource_name.split('/')[-1]
            print(f"- Customer ID: {customer_id} (Resource: {resource_name})")
            
except Exception as e:
    print(f"\n[ERROR] Google Ads API test failed: {e}")
