import os
from google.oauth2 import service_account
from googleapiclient.discovery import build

KEY_FILE = 'service-account.json'

if not os.path.exists(KEY_FILE):
    print("service-account.json not found!")
    exit(1)

# Method 1: Using Analytics Admin API (v1beta)
try:
    print("Method 1: Attempting Analytics Admin API (v1beta)...")
    credentials = service_account.Credentials.from_service_account_file(
        KEY_FILE,
        scopes=['https://www.googleapis.com/auth/analytics.readonly']
    )
    
    # Try v1beta
    admin_service = build('analyticsadmin', 'v1beta', credentials=credentials)
    
    # List accounts
    print("Fetching accounts...")
    accounts_response = admin_service.accounts().list().execute()
    accounts = accounts_response.get('accounts', [])
    print(f"Found {len(accounts)} accounts.")
    
    for account in accounts:
        account_name = account['name'] # format: "accounts/{account_id}"
        print(f"Account: {account['displayName']} ({account_name})")
        
        # List properties under this account
        properties_response = admin_service.properties().list(filter=f"parent:{account_name}").execute()
        properties = properties_response.get('properties', [])
        print(f"  Found {len(properties)} properties:")
        for prop in properties:
            print(f"  - {prop['displayName']}: {prop['name']}")
            # prop['name'] is formatted as "properties/{property_id}"
            
except Exception as e:
    print(f"Method 1 failed: {e}")

# Method 2: Using Analytics Admin API (v1alpha)
try:
    print("\nMethod 2: Attempting Analytics Admin API (v1alpha)...")
    credentials = service_account.Credentials.from_service_account_file(
        KEY_FILE,
        scopes=['https://www.googleapis.com/auth/analytics.readonly']
    )
    
    admin_service = build('analyticsadmin', 'v1alpha', credentials=credentials)
    
    # List accounts
    print("Fetching accounts...")
    accounts_response = admin_service.accounts().list().execute()
    accounts = accounts_response.get('accounts', [])
    print(f"Found {len(accounts)} accounts.")
    
    for account in accounts:
        account_name = account['name']
        print(f"Account: {account['displayName']} ({account_name})")
        
        properties_response = admin_service.properties().list(filter=f"parent:{account_name}").execute()
        properties = properties_response.get('properties', [])
        print(f"  Found {len(properties)} properties:")
        for prop in properties:
            print(f"  - {prop['displayName']}: {prop['name']}")
            
except Exception as e:
    print(f"Method 2 failed: {e}")

# Method 3: Using old Management API (v3)
try:
    print("\nMethod 3: Attempting Analytics Management API (v3)...")
    credentials = service_account.Credentials.from_service_account_file(
        KEY_FILE,
        scopes=['https://www.googleapis.com/auth/analytics.readonly']
    )
    
    service = build('analytics', 'v3', credentials=credentials)
    accounts = service.management().accounts().list().execute()
    items = accounts.get('items', [])
    print(f"Found {len(items)} accounts in v3.")
    for item in items:
        print(f"Account: {item['name']} (ID: {item['id']})")
        # List web properties
        webproperties = service.management().webproperties().list(accountId=item['id']).execute()
        props = webproperties.get('items', [])
        print(f"  Found {len(props)} web properties in v3:")
        for prop in props:
            print(f"  - {prop['name']} (ID: {prop['id']})")
except Exception as e:
    print(f"Method 3 failed: {e}")
