# Google SEO & Ads Dashboard (limzivector/SEO)

A local Flask-based analytics command center for auditing Google Search Console (GSC), Google Analytics 4 (GA4), and Google Ads performance. It connects to live Google API endpoints and falls back to a built-in mock data dashboard if credentials are not configured.

---

## ── Prerequisites

* **Python**: Version 3.10 or higher.
* **Pip**: Python package manager.

---

## ── Quick Start Setup

Follow these steps to set up and run the dashboard on your other computer:

### 1. Clone the Repository
Clone the project repository to your projects folder:
```bash
git clone https://github.com/limzivector/SEO.git /Users/ismaelbecerra/Projects/SEO
cd /Users/ismaelbecerra/Projects/SEO
```

### 2. Configure Python Virtual Environment
Initialize and activate a virtual environment to manage dependencies cleanly:
```bash
python3 -m venv venv
source venv/bin/activate
```

### 3. Install Required Libraries
Install the necessary Google Client APIs and Flask:
```bash
pip install -r requirements.txt
```

### 4. Setup Authentication Credentials
The dashboard uses two authentication strategies (OAuth 2.0 and Service Account):

#### A. Google Search Console & GA4 (Service Account Key)
1. Download your Google Cloud Service Account private key file.
2. Rename the file to `service-account.json` and place it directly in the root of the `/Users/ismaelbecerra/Projects/SEO` directory.
3. Ensure the service account email is granted Read-Only access in your Google Search Console properties and Google Analytics 4 properties.

#### B. Google Ads (OAuth 2.0 Credentials)
Create a `.env` file in the root directory and populate it with your Google Ads API credentials:
```env
GOOGLE_ADS_DEVELOPER_TOKEN="your-developer-token"
GOOGLE_ADS_CLIENT_ID="your-oauth-client-id"
GOOGLE_ADS_CLIENT_SECRET="your-oauth-client-secret"
GOOGLE_ADS_REFRESH_TOKEN="your-oauth-refresh-token"
GA4_PROPERTY_ID="your-ga4-property-id"
```

---

## ── Running the Application

Start the local Flask server:
```bash
python app.py
```
Open your browser and navigate to `http://127.0.0.1:5000` to view the visual interactive dashboard.

---

## ── Running Verification Tests

The repository includes pre-built diagnostic scripts to verify your credentials:

1. **Verify Google Search Console**:
   ```bash
   python test_gsc.py
   ```
2. **Verify Google Analytics 4**:
   ```bash
   python test_ga4.py
   ```
3. **Verify Google Ads**:
   ```bash
   python test_ads.py
   ```
4. **Test OAuth Credentials**:
   ```bash
   python test_oauth_access.py
   ```
