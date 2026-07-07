# Unified Control Center (limzivector/SEO)

This repository serves as the unified deployment source for setting up the entire agentic stack on your other computer. It contains the **Google SEO & Ads Dashboard**, the **gstack specialist reviews framework**, and the **Iron Mind automated trading bot / Forge debate client**.

---

## ── 1. Google SEO & Ads Dashboard (Root)

A Flask-based analytics command center for auditing Google Search Console (GSC), Google Analytics 4 (GA4), and Google Ads performance.

### Prerequisites & Installation:
* Requires **Python 3.10+** and **Pip**.
1. Navigate to the root directory and activate a virtual environment:
   ```bash
   cd /Users/ismaelbecerra/Projects/SEO
   python3 -m venv venv
   source venv/bin/activate
   ```
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Copy your authentication files to this machine:
   * Place your Google Cloud Service Account key file named `service-account.json` in the root folder.
   * Add a `.env` file containing your Google Ads credentials:
     ```env
     GOOGLE_ADS_DEVELOPER_TOKEN="your-developer-token"
     GOOGLE_ADS_CLIENT_ID="your-oauth-client-id"
     GOOGLE_ADS_CLIENT_SECRET="your-oauth-client-secret"
     GOOGLE_ADS_REFRESH_TOKEN="your-oauth-refresh-token"
     GA4_PROPERTY_ID="your-ga4-property-id"
     ```
4. Run the server:
   ```bash
   python app.py
   ```
   Open `http://127.0.0.1:5000` in your web browser.

---

## ── 2. gstack Skills & Web-Browser QA (`/gstack`)

The gstack framework registers plan-mode reviewer roles (CEO, Design, Eng, QA, DevEx) directly inside the Claude Code terminal CLI.

### Installation:
1. Ensure **Bun** is installed:
   ```bash
   curl -fsSL https://bun.sh/install | bash
   ```
2. Navigate to the `gstack` directory and build the binaries:
   ```bash
   cd gstack
   bun install
   ./setup
   ```
3. Run reviews inside your `claude` workspace session:
   * `/autoplan` to start a CEO -> Design -> Eng -> DevEx review loop on product specs.
   * `/spec` to frame vague concepts into actionable tickets.

---

## ── 3. Iron Mind Trading Bot & Forge Connector (`/iron-mind`)

The background Telegram daemon that manages holdings synchronization, portfolio target auditing, and the live-debate War Room.

### Setup:
1. Navigate to the directory:
   ```bash
   cd iron-mind
   ```
2. Install the required Python modules:
   ```bash
   pip install -r requirements-ci.txt
   ```
3. Setup `secrets.local.json` inside the `iron-mind/` root to point to your LAN Forge dashboard:
   ```json
   {
     "forge_url": "http://192.168.86.23:8050",
     "forge_api_key": "YOUR_FORGE_API_KEY"
   }
   ```
4. Start the background loop:
   ```bash
   python3 -u iron_mind_telegram.py
   ```
