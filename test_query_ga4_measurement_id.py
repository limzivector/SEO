import os
from google.analytics.data_v1beta import BetaAnalyticsDataClient
from google.analytics.data_v1beta.types import RunReportRequest, DateRange, Dimension, Metric

KEY_FILE = 'service-account.json'

if not os.path.exists(KEY_FILE):
    print("service-account.json not found!")
    exit(1)

client = BetaAnalyticsDataClient.from_service_account_file(KEY_FILE)

# Test if we can use the Measurement ID as the property ID
measurement_id = 'G-JYRMME92QG'

try:
    print(f"Testing GA4 query with Measurement ID directly: {measurement_id}...")
    request = RunReportRequest(
        property=f"properties/{measurement_id}",
        dimensions=[Dimension(name="date")],
        metrics=[Metric(name="activeUsers")],
        date_ranges=[DateRange(start_date="7daysAgo", end_date="today")]
    )
    response = client.run_report(request)
    print("SUCCESS! Measurement ID worked!")
except Exception as e:
    print(f"Failed: {e}")
