from __future__ import annotations
#!/usr/bin/env python3
"""
scripts/robinhood_auth.py

Interactive helper to establish the Robinhood live session.
This script is intended to be run by the operator in an interactive shell.
It reads/updates RH_USERNAME and RH_PASSWORD in the .env file,
performs the login challenge (including SMS/MFA prompts),
and creates the persistent 'iron_mind_rh.pickle' session.
"""

import os
import sys
from pathlib import Path

# Add root folder to sys.path
BASE_DIR = Path(__file__).parent.parent.resolve()
sys.path.append(str(BASE_DIR))

# Helper to read/write env
_ENV_PATH = BASE_DIR / ".env"

def load_env_vars():
    vars_dict = {}
    if _ENV_PATH.exists():
        for line in _ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, val = line.partition("=")
            vars_dict[k.strip()] = val.strip().strip('"').strip("'")
    return vars_dict

def save_env_vars(vars_dict):
    lines = []
    # If the file exists, we will update the keys in place or append them
    existing_lines = []
    if _ENV_PATH.exists():
        existing_lines = _ENV_PATH.read_text(encoding="utf-8").splitlines()
    
    keys_written = set()
    for line in existing_lines:
        line_stripped = line.strip()
        if line_stripped and not line_stripped.startswith("#") and "=" in line_stripped:
            k, sep, val = line.partition("=")
            k_strip = k.strip()
            if k_strip in vars_dict:
                lines.append(f"{k_strip}={vars_dict[k_strip]}")
                keys_written.add(k_strip)
                continue
        lines.append(line)
        
    for k, v in vars_dict.items():
        if k not in keys_written:
            lines.append(f"{k}={v}")
            
    _ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")

def main():
    print("=" * 60)
    print("      IRON MIND - ROBINHOOD AUTHENTICATION UTILITY")
    print("=" * 60)
    print("This utility will establish a secure, persistent session with Robinhood")
    print("and cache the credentials/cookies locally.")
    print()
    
    env = load_env_vars()
    username = env.get("RH_USERNAME", "")
    password = env.get("RH_PASSWORD", "")
    
    print(f"Current Configured Username: {username or '(None)'}")
    
    change = input("Do you want to enter/update credentials? (y/N): ").strip().lower()
    if change == 'y' or not username or not password:
        username = input("Enter Robinhood Email/Username: ").strip()
        password = input("Enter Robinhood Password: ").strip()
        if not username or not password:
            print("Error: Username and password are required.")
            sys.exit(1)
        save_env_vars({"RH_USERNAME": username, "RH_PASSWORD": password})
        print("Updated .env file securely.")
        print()
        
    print("Initiating Robinhood login handshake...")
    print("Note: If MFA/SMS is active on your account, you will be prompted below.")
    print()
    
    try:
        import robin_stocks.robinhood as r
    except ImportError:
        print("Error: 'robin_stocks' is not installed. Installing now...")
        import subprocess, os as _os
        _nw = getattr(subprocess, "CREATE_NO_WINDOW", 0) if _os.name == "nt" else 0
        subprocess.check_call([sys.executable, "-m", "pip", "install", "robin_stocks"],
                              creationflags=_nw)
        import robin_stocks.robinhood as r
        
    try:
        # Perform standard login
        # Under the hood, if SMS MFA is required, robin_stocks will block and
        # print 'Enter MFA code: ' to stdin.
        res = r.login(
            username=username,
            password=password,
            store_session=True,
            pickle_name="iron_mind_rh.pickle"
        )
        print()
        print("=" * 60)
        print("SUCCESS: Session established!")
        print("Persistent cookie saved as 'iron_mind_rh.pickle'.")
        print("All subsequent runs will load this session automatically.")
        print("=" * 60)
        
        # Test fetching a small piece of data
        profile = r.build_user_profile()
        if profile:
            print(f"Verified identity: {profile.get('first_name', '')} {profile.get('last_name', '')}")
            
    except Exception as e:
        print(f"Login failed: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()
