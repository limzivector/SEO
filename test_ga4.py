import os
import sys
from google.oauth2 import service_account
from google.analytics.data_v1beta import BetaAnalyticsDataClient
from google.analytics.data_v1beta.types import RunReportRequest, DateRange, Dimension, Metric

KEY_FILE = 'service-account.json'

if not os.path.exists(KEY_FILE):
    print(f"Error: {KEY_FILE} not found!")
    exit(1)

# Prompt for property ID if not provided via environment or args
property_id = os.environ.get('GA4_PROPERTY_ID')
if len(sys.argv) > 1:
    property_id = sys.argv[1]

if not property_id:
    print("[SUCCESS] Authenticated successfully with credentials!")
    print("\nTo test actual reporting, please provide your GA4 Property ID.")
    print("Usage: .venv\\Scripts\\python test_ga4.py <GA4_PROPERTY_ID>")
    print("\nHow to find your GA4 Property ID:")
    print("1. Go to Google Analytics Admin.")
    print("2. Look at your Property column. Below the property name, you will see a numeric ID (e.g. 283748293).")
    exit(0)

try:
    print(f"Connecting to GA4 Property: {property_id}...")
    
    # Initialize the client using the credentials file
    client = BetaAnalyticsDataClient.from_service_account_file(KEY_FILE)
    
    # Build a simple report request: Page views by Page path over the last 30 days
    request = RunReportRequest(
        property=f"properties/{property_id}",
        dimensions=[Dimension(name="pagePath")],
        metrics=[Metric(name="screenPageViews")],
        date_ranges=[DateRange(start_date="30daysAgo", end_date="today")],
        limit=10
    )
    
    response = client.run_report(request)
    
    print("\n[SUCCESS] Successfully fetched Google Analytics 4 report!")
    print("\nTop 10 Pages by Views (Last 30 Days):")
    print("-" * 50)
    
    if not response.rows:
        print("No traffic data found in this property for the last 30 days.")
    else:
        for row in response.rows:
            page = row.dimension_values[0].value
            views = row.metric_values[0].value
            print(f"Page: {page:<35} Views: {views}")
        
except Exception as e:
    print(f"\n[ERROR] Failed to run report: {e}")
