from __future__ import annotations
import pytest
import os
import json
import time
from unittest.mock import patch, MagicMock

# Force environment so it doesn't fail on missing creds before lazy import
os.environ["RH_USERNAME"] = "testuser"
os.environ["RH_PASSWORD"] = "testpass"

import iron_mind_robinhood as rh_mod

@pytest.fixture(autouse=True)
def clean_env():
    # Remove _relogin_attempts state
    rh_mod._relogin_attempts = []
    
    # Reset lazy loaded library state so we can mock imports
    rh_mod._rh = None
    rh_mod._logged_in = False
    
    yield

def test_persistent_device_token_is_generated_and_saved(tmp_path):
    # Mock secrets path to be inside tmp_path
    patcher = patch('os.path.dirname', return_value=str(tmp_path))
    patcher.start()
    
    try:
        # Load the module, which triggers the monkey patch
        rh_lib = rh_mod._lazy_import_robin_stocks()
        from robin_stocks.robinhood import authentication as auth
        
        # Test generation and persistence
        token1 = auth.generate_device_token()
        assert token1 is not None
        
        # Check if saved to json
        secrets_path = os.path.join(str(tmp_path), "secrets.local.json")
        assert os.path.exists(secrets_path)
        with open(secrets_path, "r") as f:
            secrets = json.load(f)
        assert secrets.get("RH_DEVICE_TOKEN") == token1
        
        # Test reuse
        token2 = auth.generate_device_token()
        assert token1 == token2, "Device token should be stable after generation"
    finally:
        patcher.stop()

@patch('time.time')
@patch('time.sleep')
def test_validate_sherrif_id_robust_polling_with_429_backoff(mock_sleep, mock_time):
    # We want to mock request_post and request_get
    rh_lib = rh_mod._lazy_import_robin_stocks()
    from robin_stocks.robinhood import authentication as auth

    mock_time.side_effect = [0, 0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 110, 120]  # Simulates time advancing

    with patch.object(auth, 'request_post') as mock_post, \
         patch.object(auth, 'request_get') as mock_get:
         
        # mock pathfinder response
        mock_post.return_value = {"id": "test_machine_id"}
        
        # mock inquiries response (triggers prompt)
        mock_get.side_effect = [
            {"context": {"sheriff_challenge": {"type": "prompt", "status": "issued", "id": "chal_1"}}}, # inquiries loop 1
            None, # prompt status 429
            None, # prompt status 429
            {"challenge_status": "validated"}, # prompt status success
        ]
        
        # Second post to inquiries_payload returns approved
        mock_post.side_effect = [
            {"id": "test_machine_id"},
            {"type_context": {"result": "workflow_status_approved"}}
        ]
        
        # Should not raise exception
        auth._validate_sherrif_id("test_token", "wf_1")
        
        # Check sleep was called to confirm backoff happened
        assert mock_sleep.call_count >= 3
        # First 429 backoff was around 5, second was 10, then success.


@patch('time.time')
def test_max_3_attempts_per_hour(mock_time):
    # Force _lazy_import_robin_stocks to return a dummy to bypass import
    with patch('iron_mind_robinhood._lazy_import_robin_stocks', return_value=MagicMock()):
        with patch('iron_mind_robinhood.rh_credentials_present', return_value=True):
            with patch('iron_mind_robinhood._rh_session_alive', return_value=False):
                with patch('iron_mind_robinhood._relogin_soft', return_value={"ok": False, "message": "fail"}):
                    
                    mock_time.return_value = 1000
                    r1 = rh_mod.rh_session_keepalive()
                    assert r1["action"] == "relogin_failed"
                    
                    mock_time.return_value = 1100
                    r2 = rh_mod.rh_session_keepalive()
                    assert r2["action"] == "relogin_failed"
                    
                    mock_time.return_value = 1200
                    r3 = rh_mod.rh_session_keepalive()
                    assert r3["action"] == "relogin_failed"
                    
                    # 4th attempt in same hour should be blocked!
                    mock_time.return_value = 1300
                    r4 = rh_mod.rh_session_keepalive()
                    assert r4["action"] == "reauth_pending_backoff"
                    assert "max 3 automated relogin attempts" in r4["message"]
                    
                    # But if we jump 2 hours into the future, it works again
                    mock_time.return_value = 10000
                    r5 = rh_mod.rh_session_keepalive()
                    assert r5["action"] == "relogin_failed" # attempt goes through
