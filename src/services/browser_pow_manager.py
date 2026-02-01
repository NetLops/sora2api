"""Browser-based POW Manager using Nodriver

This module provides a persistent browser-based approach to obtain POW tokens
for Sora API calls using Nodriver (anti-detection Chrome wrapper).

Nodriver is the successor to Undetected-Chromedriver, communicating directly
without WebDriver, able to bypass most anti-bot detection systems.
"""
import asyncio
from typing import Optional, Dict, Any, List
from ..core.config import config
from ..core.logger import debug_logger

try:
    import nodriver
    NODRIVER_AVAILABLE = True
except ImportError:
    NODRIVER_AVAILABLE = False
    nodriver = None


class BrowserPowManager:
    """Browser-based POW manager using Nodriver
    
    Maintains a persistent browser session that:
    1. Opens chatgpt.com to get oai-did and pass Cloudflare turnstile
    2. Opens sora.chatgpt.com to keep SentinelSDK ready
    3. Executes SentinelSDK.token() for each POW request
    4. Handles 403 CF challenge failures by reinitializing
    """
    
    def __init__(self, proxy_url: Optional[str] = None, user_data_dir: Optional[str] = None):
        self._proxy_url = proxy_url
        self._user_data_dir = user_data_dir
        self._browser = None
        self._tab = None
        self._page = None  # The main page for sora.chatgpt.com
        self._oai_did: Optional[str] = None
        self._cf_clearance: Optional[str] = None
        self._initialized = False
        self._lock = asyncio.Lock()
        self._reinit_lock = asyncio.Lock()
    
    @property
    def is_available(self) -> bool:
        """Check if Nodriver is available"""
        return NODRIVER_AVAILABLE
    
    @property
    def is_initialized(self) -> bool:
        """Check if browser is initialized and ready"""
        return self._initialized and self._tab is not None
    
    @property
    def oai_did(self) -> Optional[str]:
        """Get current oai-did"""
        return self._oai_did
    
    @property
    def cf_clearance(self) -> Optional[str]:
        """Get current cf_clearance cookie"""
        return self._cf_clearance
    
    def _build_browser_args(self, headless: bool) -> List[str]:
        """Build browser launch arguments"""
        args = [
            '--window-size=1920,1080',
            '--lang=en-US',
            '--accept-lang=en-US',
            '--disable-background-networking',
            '--disable-sync',
            '--disable-translate',
            '--no-sandbox',  # Required for some environments
            '--disable-dev-shm-usage',  # Prevent shared memory issues
        ]
        
        # Add proxy if configured
        if self._proxy_url:
            from urllib.parse import urlparse
            parsed = urlparse(self._proxy_url)
            scheme = parsed.scheme or "http"
            
            # SOCKS5 proxy
            if scheme.lower() in ('socks', 'socks5', 'socks4'):
                if parsed.username and parsed.password:
                    proxy_arg = f"socks5://{parsed.username}:{parsed.password}@{parsed.hostname}:{parsed.port}"
                else:
                    proxy_arg = f"socks5://{parsed.hostname}:{parsed.port}"
                args.append(f'--proxy-server={proxy_arg}')
            # HTTP proxy without auth
            elif not parsed.username:
                args.append(f'--proxy-server={parsed.hostname}:{parsed.port}')
            # HTTP proxy with auth - Chrome doesn't support this directly
            # Would need extension, skip for now
        
        # Headless mode
        if headless:
            args.append('--headless=new')
        
        return args
    
    async def _get_cookies(self) -> List[Dict]:
        """Get all cookies from browser"""
        try:
            from nodriver import cdp
            result = await self._tab.send(cdp.network.get_cookies())
            cookies = []
            for cookie in result:
                cookie_dict = {
                    "name": getattr(cookie, 'name', ''),
                    "value": getattr(cookie, 'value', ''),
                    "domain": getattr(cookie, 'domain', ''),
                    "path": getattr(cookie, 'path', '/'),
                    "secure": getattr(cookie, 'secure', False),
                    "httpOnly": getattr(cookie, 'http_only', False),
                }
                cookies.append(cookie_dict)
            return cookies
        except Exception as e:
            debug_logger.log_info(f"[BrowserPow] Failed to get cookies: {e}")
            return []
    
    async def _set_cookie(self, name: str, value: str, domain: str, path: str = "/") -> bool:
        """Set a cookie in the browser"""
        try:
            from nodriver import cdp
            await self._tab.send(cdp.network.set_cookie(
                name=name,
                value=value,
                domain=domain,
                path=path
            ))
            return True
        except Exception as e:
            debug_logger.log_info(f"[BrowserPow] Failed to set cookie: {e}")
            return False
    
    async def _enable_mobile_emulation(self):
        """Enable mobile device emulation via CDP (Chrome DevTools Protocol)
        
        Emulates Nexus 5 device like Chrome DevTools toggle device toolbar
        """
        try:
            from nodriver import cdp
            
            # Mobile device metrics (Nexus 5)
            mobile_width = 360
            mobile_height = 640
            device_scale_factor = 3
            mobile = True
            
            # Mobile User-Agent
            mobile_ua = "Mozilla/5.0 (Linux; Android 6.0; Nexus 5 Build/MRA58N) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
            
            # Set device metrics override (viewport size, scale, mobile mode)
            await self._tab.send(cdp.emulation.set_device_metrics_override(
                width=mobile_width,
                height=mobile_height,
                device_scale_factor=device_scale_factor,
                mobile=mobile
            ))
            
            # Set touch emulation
            await self._tab.send(cdp.emulation.set_touch_emulation_enabled(
                enabled=True,
                max_touch_points=5
            ))
            
            # Set User-Agent override
            await self._tab.send(cdp.emulation.set_user_agent_override(
                user_agent=mobile_ua,
                accept_language="en-US",
                platform="Android"
            ))
            
            debug_logger.log_info(f"[BrowserPow] Mobile emulation enabled: Nexus 5 ({mobile_width}x{mobile_height})")
            
        except Exception as e:
            debug_logger.log_info(f"[BrowserPow] Failed to enable mobile emulation: {e}")
    
    async def initialize(self, headless: bool = True) -> bool:
        """Initialize the browser and prepare for POW requests
        
        This performs the two-phase initialization:
        1. Open chatgpt.com to get oai-did and pass CF turnstile
        2. Open sora.chatgpt.com to load SentinelSDK
        
        Args:
            headless: Run browser in headless mode
            
        Returns:
            True if initialization successful, False otherwise
        """
        if not NODRIVER_AVAILABLE:
            debug_logger.log_info("[BrowserPow] Nodriver not available. Install with: pip install nodriver")
            return False
        
        async with self._lock:
            if self._initialized:
                return True
            
            try:
                debug_logger.log_info("[BrowserPow] Initializing Nodriver browser...")
                
                # Build browser arguments
                browser_args = self._build_browser_args(headless)
                
                if self._proxy_url:
                    debug_logger.log_info(f"[BrowserPow] Using proxy: {self._proxy_url}")
                else:
                    debug_logger.log_info("[BrowserPow] No proxy configured")
                
                # Launch browser with nodriver
                debug_logger.log_info(f"[BrowserPow] Launch options: headless={headless}, user_data_dir={self._user_data_dir}")
                self._browser = await nodriver.start(
                    headless=False if '--headless=new' in browser_args else headless,
                    browser_args=browser_args,
                    lang="en-US",
                    user_data_dir=self._user_data_dir
                )
                
                # Get main tab
                self._tab = self._browser.main_tab
                debug_logger.log_info("[BrowserPow] Browser started successfully")
                
                # Enable mobile device emulation via CDP (like Chrome DevTools)
                await self._enable_mobile_emulation()
                
                # Phase 1: Get oai-did from chatgpt.com
                debug_logger.log_info("[BrowserPow] Phase 1: Getting oai-did from chatgpt.com...")
                phase1_ok = await self._phase1_get_oai_did()
                if not phase1_ok:
                    debug_logger.log_info("[BrowserPow] Phase 1 failed")
                    await self.close()
                    return False
                
                # Phase 2: Open sora.chatgpt.com and wait for SDK
                debug_logger.log_info("[BrowserPow] Phase 2: Opening sora.chatgpt.com...")
                phase2_ok = await self._phase2_open_sora()
                if not phase2_ok:
                    debug_logger.log_info("[BrowserPow] Phase 2 failed")
                    await self.close()
                    return False
                
                self._initialized = True
                debug_logger.log_info("[BrowserPow] Initialization complete")
                return True
                
            except Exception as e:
                debug_logger.log_info(f"[BrowserPow] Initialization error: {e}")
                import traceback
                debug_logger.log_info(f"[BrowserPow] Traceback: {traceback.format_exc()}")
                await self.close()
                return False
    
    async def _phase1_get_oai_did(self) -> bool:
        """Phase 1: Navigate to chatgpt.com and get oai-did cookie
        
        Also waits for Cloudflare challenge to pass if needed.
        """
        try:
            # Navigate to chatgpt.com
            await self._tab.get("https://chatgpt.com/")
            
            # Wait for page to load and CF challenge to complete
            # TODO: 自动化点击完成 提升通过率
            for attempt in range(30):  # Wait up to 30 seconds
                cookies = await self._get_cookies()
                for cookie in cookies:
                    if cookie.get('name') == 'oai-did':
                        self._oai_did = cookie.get('value')
                        debug_logger.log_info(f"[BrowserPow] Got oai-did: {self._oai_did[:8]}...")
                if self._oai_did:
                    break
                await asyncio.sleep(1)
            
            if not self._oai_did:
                # Fallback: generate a UUID
                import uuid
                self._oai_did = str(uuid.uuid4())
                debug_logger.log_info(f"[BrowserPow] Generated fallback oai-did: {self._oai_did[:8]}...")
            
            return True
        except Exception as e:
            debug_logger.log_info(f"[BrowserPow] Phase 1 error: {e}")
            return False
    
    async def _init_sentinel_sdk(self) -> bool:
        """Initialize SentinelSDK and wait for it to be ready
        
        Call SentinelSDK.init('sora_init', oai_did) and wait for Promise to be fulfilled.
        This should be called once during initialization.
        
        Returns:
            True if init successful, False otherwise
        """
        try:
            seed = self._oai_did or ""
            debug_logger.log_info(f"[BrowserPow] Initializing SentinelSDK with sora_init...")
            
            init_js_code = f'''
                window.__initResult = undefined;
                window.__initError = null;
                window.__initDone = false;
                window.__initPromise = window.SentinelSDK.init("sora_init", "{seed}");
                window.__initPromise.then(result => {{
                    window.__initResult = result;
                    window.__initDone = true;
                }}).catch(e => {{
                    window.__initError = e.message;
                    window.__initDone = true;
                }});
                "init_started"
            '''
            
            await self._tab.evaluate(init_js_code)
            
            # Poll for init completion - wait for Promise to be fulfilled
            for attempt in range(30):  # Wait up to 15 seconds for init
                await asyncio.sleep(0.5)
                
                # Check if init is done (Promise fulfilled or rejected)
                init_done = await self._tab.evaluate("window.__initDone")
                if init_done:
                    init_error = await self._tab.evaluate("window.__initError")
                    if init_error:
                        debug_logger.log_info(f"[BrowserPow] SentinelSDK.init error: {init_error}")
                        return False
                    else:
                        init_result = await self._tab.evaluate("window.__initResult")
                        debug_logger.log_info(f"[BrowserPow] SentinelSDK.init completed, result: {init_result is not None}")
                        return True
                
                # Log progress every 2 seconds
                if attempt % 4 == 0:
                    debug_logger.log_info(f"[BrowserPow] Waiting for init... attempt {attempt + 1}/30")
            
            debug_logger.log_info("[BrowserPow] SentinelSDK.init timeout")
            return False
            
        except Exception as e:
            debug_logger.log_info(f"[BrowserPow] SentinelSDK.init error: {e}")
            return False
    
    async def _build_sentinel_token(self, pow_token_data: dict, flow: str) -> Optional[str]:
        """Build complete sentinel token by calling /backend-api/sentinel/req
        
        This method:
        1. Calls /backend-api/sentinel/req with flow + '__auto' suffix
        2. Returns the complete sentinel token JSON
        
        Args:
            pow_token_data: Initial token dict from SentinelSDK.token() containing p, t, c, id, flow
            flow: The base flow identifier (e.g., 'sora_2_create_task')
            
        Returns:
            Complete sentinel token JSON string or None if failed
        """
        import json
        
        try:
            # Extract the 'p' field from the initial token as the POW token
            pow_token = pow_token_data.get('p', '')
            req_id = pow_token_data.get('id', '') or self._oai_did or ""
            
            # The request flow should have '__auto' suffix
            request_flow = f"{flow}__auto"
            
            # Prepare request payload
            request_payload = {
                "p": pow_token,
                "id": req_id,
                "flow": request_flow
            }
            
            # Get User-Agent from browser
            user_agent = await self._tab.evaluate("navigator.userAgent")
            
            # Use fetch API in browser to call sentinel/req (avoids CORS issues)
            debug_logger.log_info(f"[BrowserPow] Calling /backend-api/sentinel/req with flow={request_flow}...")
            
            fetch_js = f'''
                window.__sentinelReqResult = null;
                window.__sentinelReqError = null;
                window.__sentinelReqDone = false;
                (async () => {{
                    try {{
                        const response = await fetch("https://chatgpt.com/backend-api/sentinel/req", {{
                            method: "POST",
                            headers: {{
                                "Accept": "*/*",
                                "Content-Type": "text/plain;charset=UTF-8",
                                "Origin": "https://chatgpt.com",
                                "Referer": "https://chatgpt.com/backend-api/sentinel/frame.html"
                            }},
                            body: JSON.stringify({json.dumps(request_payload)}),
                            credentials: "include"
                        }});
                        if (!response.ok) {{
                            throw new Error("HTTP " + response.status);
                        }}
                        const data = await response.json();
                        window.__sentinelReqResult = data;
                    }} catch (e) {{
                        window.__sentinelReqError = e.message;
                    }} finally {{
                        window.__sentinelReqDone = true;
                    }}
                }})();
                "started"
            '''
            
            await self._tab.evaluate(fetch_js)
            
            # Poll for completion
            for _ in range(30):  # Wait up to 15 seconds
                await asyncio.sleep(0.5)
                done = await self._tab.evaluate("window.__sentinelReqDone")
                if done:
                    break
            
            error = await self._tab.evaluate("window.__sentinelReqError")
            if error:
                debug_logger.log_info(f"[BrowserPow] sentinel/req error: {error}")
                return None
            
            resp = await self._tab.evaluate("window.__sentinelReqResult")
            if not resp:
                debug_logger.log_info("[BrowserPow] sentinel/req returned empty response")
                return None
            
            # Debug log the response type and content
            debug_logger.log_info(f"[BrowserPow] sentinel/req response type: {type(resp).__name__}")
            import json
            try:
                resp_preview = json.dumps(resp, ensure_ascii=False)[:500] if isinstance(resp, (dict, list)) else str(resp)[:500]
                debug_logger.log_info(f"[BrowserPow] sentinel/req response preview: {resp_preview}")
            except:
                debug_logger.log_info(f"[BrowserPow] sentinel/req response: {str(resp)[:500]}")
            
            # Helper function to recursively convert list format to dict
            def convert_list_to_dict(data):
                """Convert [[key, {type, value}], ...] format to {key: value, ...}"""
                if not isinstance(data, list):
                    return data
                
                result = {}
                for item in data:
                    if isinstance(item, list) and len(item) >= 2:
                        key = item[0]
                        val_obj = item[1]
                        
                        if isinstance(val_obj, dict) and 'value' in val_obj:
                            # Simple value: {type: ..., value: ...}
                            result[key] = val_obj['value']
                        elif isinstance(val_obj, list):
                            # Nested list - recursively convert
                            result[key] = convert_list_to_dict(val_obj)
                        elif isinstance(val_obj, dict):
                            result[key] = val_obj
                        else:
                            result[key] = val_obj
                return result
            
            # Convert list response format to dict
            if isinstance(resp, list):
                resp = convert_list_to_dict(resp)
                debug_logger.log_info(f"[BrowserPow] Converted list response to dict with keys: {list(resp.keys())}")
            
            # Handle case where resp is still not a dict
            if not isinstance(resp, dict):
                debug_logger.log_info(f"[BrowserPow] Unexpected response type after conversion: {type(resp).__name__}")
                return None
            
            # Log parsed response - turnstile may now be a dict with 'dx' key
            token_value = resp.get('token', '')
            turnstile = resp.get('turnstile', {})
            proofofwork = resp.get('proofofwork', {})
            
            # If turnstile or proofofwork are still lists, convert them
            if isinstance(turnstile, list):
                turnstile = convert_list_to_dict(turnstile)
                debug_logger.log_info(f"[BrowserPow] Converted turnstile list to dict with keys: {list(turnstile.keys()) if isinstance(turnstile, dict) else 'N/A'}")
            
            if isinstance(proofofwork, list):
                proofofwork = convert_list_to_dict(proofofwork)
                debug_logger.log_info(f"[BrowserPow] Converted proofofwork list to dict with keys: {list(proofofwork.keys()) if isinstance(proofofwork, dict) else 'N/A'}")
            
            turnstile_dx = turnstile.get('dx', '') if isinstance(turnstile, dict) else turnstile
            
            # Debug: print proofofwork type and value
            debug_logger.log_info(f"[BrowserPow] proofofwork type: {type(proofofwork).__name__}, value: {str(proofofwork)[:200]}")
            
            debug_logger.log_info(f"[BrowserPow] Parsed response: token_len={len(str(token_value))}, turnstile_dx_len={len(str(turnstile_dx))}, pow_required={proofofwork.get('required') if isinstance(proofofwork, dict) else 'N/A'}")
            
            # Handle secondary POW if required
            final_pow_token = pow_token
            if isinstance(proofofwork, dict) and proofofwork.get("required"):
                seed = proofofwork.get("seed", "")
                difficulty = proofofwork.get("difficulty", "")
                if seed and difficulty:
                    debug_logger.log_info(f"[BrowserPow] Secondary POW required, solving with difficulty={difficulty}...")
                    
                    # Solve POW using Python (faster than browser)
                    secondary_pow = await self._solve_pow(seed, difficulty, user_agent)
                    if secondary_pow:
                        final_pow_token = "gAAAAAB" + secondary_pow
                        debug_logger.log_info("[BrowserPow] Secondary POW solved successfully")
                    else:
                        debug_logger.log_info("[BrowserPow] Secondary POW failed, using initial token")
            
            # Ensure token ends with ~S
            if not final_pow_token.endswith("~S"):
                final_pow_token = final_pow_token + "~S"
            
            # Helper function to extract dx value from nested list format
            def extract_dx_value(data):
                """Extract dx value from nested list format like [["required", {...}], ["dx", {"value": "..."}]]"""
                if isinstance(data, str):
                    return data
                if isinstance(data, dict):
                    return data.get('dx', '')
                if isinstance(data, list):
                    # Look for ["dx", {"value": "..."}] pattern
                    for item in data:
                        if isinstance(item, list) and len(item) >= 2:
                            if item[0] == 'dx':
                                val_obj = item[1]
                                if isinstance(val_obj, dict) and 'value' in val_obj:
                                    return val_obj['value']
                                return val_obj
                return ''
            
            # Build final sentinel token JSON
            # Use the original flow (without __auto suffix) for the final token
            # Handle both dict, string, and nested list formats for turnstile and token
            raw_dx = extract_dx_value(turnstile_dx) if turnstile_dx else ""
            # If turnstile_dx extraction failed, try from raw turnstile
            if not raw_dx and turnstile:
                raw_dx = extract_dx_value(turnstile)
            c_value = token_value if token_value else ""
            
            # The 't' value needs to be processed through SentinelSDK's Ot() function
            # Ot() decrypts/transforms the dx value into the correct format
            t_value = ""
            if raw_dx:
                try:
                    debug_logger.log_info(f"[BrowserPow] Processing dx through Ot(): raw_dx_len={len(raw_dx)}")
                    
                    # Escape the raw_dx value for safe JavaScript embedding
                    # The dx value is base64 so it should be safe, but escape quotes just in case
                    escaped_dx = raw_dx.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n').replace('\r', '\\r')
                    
                    # The Ot() function is loaded as part of SentinelSDK on the page
                    process_dx_js = f'''
                        window.__processedDx = null;
                        window.__processedDxError = null;
                        window.__processedDxDone = false;
                        (async () => {{
                            try {{
                                // Try different possible function names for the Ot processor
                                if (typeof window.Ot === 'function') {{
                                    window.__processedDx = await window.Ot("{escaped_dx}");
                                }} else if (typeof Ot === 'function') {{
                                    window.__processedDx = await Ot("{escaped_dx}");
                                }} else {{
                                    // If Ot is not directly available, the dx may need to be used as-is
                                    // or processed through SentinelSDK internal methods
                                    window.__processedDxError = "Ot function not available in window context";
                                }}
                            }} catch (e) {{
                                window.__processedDxError = e.message || String(e);
                            }} finally {{
                                window.__processedDxDone = true;
                            }}
                        }})();
                        "started"
                    '''
                    await self._tab.evaluate(process_dx_js)
                    
                    # Poll for completion
                    for _ in range(30):  # Wait up to 15 seconds
                        await asyncio.sleep(0.5)
                        done = await self._tab.evaluate("window.__processedDxDone")
                        if done:
                            break
                    
                    processed_dx = await self._tab.evaluate("window.__processedDx")
                    if processed_dx:
                        t_value = processed_dx
                        debug_logger.log_info(f"[BrowserPow] Processed dx through Ot(): result_len={len(str(t_value))}")
                    else:
                        error = await self._tab.evaluate("window.__processedDxError")
                        debug_logger.log_info(f"[BrowserPow] Ot() processing failed: {error}, using raw dx")
                        t_value = raw_dx
                except Exception as e:
                    debug_logger.log_info(f"[BrowserPow] Error processing dx through Ot(): {e}, using raw dx")
                    t_value = raw_dx
            
            debug_logger.log_info(f"[BrowserPow] Building token: t_value type={type(t_value).__name__}, len={len(str(t_value))}")
            
            sentinel_token = {
                "p": final_pow_token,
                "t": t_value,
                "c": c_value,
                "id": req_id,
                "flow": flow  # Original flow without __auto
            }
            
            result = json.dumps(sentinel_token, ensure_ascii=False, separators=(",", ":"))
            debug_logger.log_info(f"[BrowserPow] Sentinel token built: p_prefix={final_pow_token[:15]}..., t_len={len(str(sentinel_token['t']))}, c_len={len(str(sentinel_token['c']))}")
            return result
            
        except Exception as e:
            debug_logger.log_info(f"[BrowserPow] _build_sentinel_token error: {e}")
            import traceback
            debug_logger.log_info(f"[BrowserPow] Traceback: {traceback.format_exc()}")
            return None
    
    async def _solve_pow(self, seed: str, difficulty: str, user_agent: str) -> Optional[str]:
        """Solve POW challenge using SHA3-512 hash collision
        
        Args:
            seed: POW seed from server
            difficulty: POW difficulty from server
            user_agent: Browser's User-Agent
            
        Returns:
            Base64-encoded POW solution or None if failed
        """
        try:
            import random
            import time
            import hashlib
            import base64
            import json as json_mod
            from uuid import uuid4
            from datetime import datetime
            
            # Get current time in browser format
            now = datetime.now()
            if time.daylight and time.localtime().tm_isdst > 0:
                utc_offset_seconds = -time.altzone
            else:
                utc_offset_seconds = -time.timezone
            offset_hours = utc_offset_seconds // 3600
            offset_minutes = abs(utc_offset_seconds % 3600) // 60
            offset_sign = '+' if offset_hours >= 0 else '-'
            offset_str = f"{offset_sign}{abs(offset_hours):02d}{offset_minutes:02d}"
            tz_name = time.tzname[1] if time.daylight and time.localtime().tm_isdst > 0 else time.tzname[0]
            time_str = now.strftime("%a %b %d %Y %H:%M:%S") + f" GMT{offset_str} ({tz_name})"
            
            perf_time = random.uniform(10000, 100000)
            
            config_list = [
                random.choice([1266, 1536, 1920, 2560]),  # screen size
                time_str,  # time string
                random.choice([4294967296, 4294705152, 2147483648]),  # jsHeapSizeLimit
                0,  # iteration count (dynamic)
                user_agent,  # UA
                random.choice([
                    "https://sora-cdn.oaistatic.com/_next/static/chunks/main-app-5f0c58611778fb36.js",
                    "https://chatgpt.com/backend-api/sentinel/sdk.js",
                ]),
                None,  # must be null
                "en-US",  # language
                "en-US,en",  # languages
                random.randint(2, 10),  # random initial value
                random.choice([
                    "mimeTypes−[object MimeTypeArray]",
                    "userAgentData−[object NavigatorUAData]",
                    "hardwareConcurrency−32",
                ]),
                random.choice(["__reactContainer$3k0e9yog4o3", "location", "body"]),
                random.choice(["getSelection", "btoa", "__next_s", "crossOriginIsolated"]),
                perf_time,
                str(uuid4()),
                "",
                random.choice([4, 8, 12, 16, 24, 32]),  # cores
                time.time() * 1000 - perf_time,  # time origin
            ]
            
            diff_len = len(difficulty) // 2
            seed_encoded = seed.encode()
            target_diff = bytes.fromhex(difficulty)
            
            static_part1 = (json_mod.dumps(config_list[:3], separators=(',', ':'), ensure_ascii=False)[:-1] + ',').encode()
            static_part2 = (',' + json_mod.dumps(config_list[4:9], separators=(',', ':'), ensure_ascii=False)[1:-1] + ',').encode()
            static_part3 = (',' + json_mod.dumps(config_list[10:], separators=(',', ':'), ensure_ascii=False)[1:]).encode()
            initial_j = config_list[9]
            
            max_iterations = 500000
            for i in range(max_iterations):
                dynamic_i = str(i).encode()
                dynamic_j = str(initial_j + (i + 29) // 30).encode()
                
                final_json = static_part1 + dynamic_i + static_part2 + dynamic_j + static_part3
                b64_encoded = base64.b64encode(final_json)
                
                hash_value = hashlib.sha3_512(seed_encoded + b64_encoded).digest()
                
                if hash_value[:diff_len] <= target_diff:
                    return b64_encoded.decode()
            
            debug_logger.log_info(f"[BrowserPow] POW solving exceeded max iterations ({max_iterations})")
            return None
            
        except Exception as e:
            debug_logger.log_info(f"[BrowserPow] _solve_pow error: {e}")
            return None
    
    async def _phase2_open_sora(self) -> bool:
        """Phase 2: Open sora.chatgpt.com and wait for SentinelSDK to load
        
        Keeps the page open for subsequent POW requests.
        """
        try:
            # Set oai-did cookie for sora domain
            if self._oai_did:
                await self._set_cookie('oai-did', self._oai_did, 'sora.chatgpt.com')
            
            # Navigate to sora.chatgpt.com
            await self._tab.get("https://sora.chatgpt.com/")
            
            # Wait for CF challenge if needed and get cf_clearance
            for attempt in range(30):
                cookies = await self._get_cookies()
                for cookie in cookies:
                    if cookie.get('name') == 'cf_clearance' and cookie.get('domain', '').endswith('chatgpt.com'):
                        self._cf_clearance = cookie.get('value')
                        debug_logger.log_info(f"[BrowserPow] Got cf_clearance: {self._cf_clearance[:16]}...")
                        break
                if self._cf_clearance:
                    break
                await asyncio.sleep(1)
            
            # Wait for SentinelSDK to be available
            for attempt in range(30):
                try:
                    sdk_check = await self._tab.evaluate("typeof window.SentinelSDK !== 'undefined'")
                    if sdk_check:
                        debug_logger.log_info("[BrowserPow] SentinelSDK is available")
                        # Initialize SentinelSDK once during startup
                        init_ok = await self._init_sentinel_sdk()
                        if not init_ok:
                            debug_logger.log_info("[BrowserPow] SentinelSDK init failed, but continuing...")
                        return True
                except:
                    pass
                await asyncio.sleep(1)
            
            debug_logger.log_info("[BrowserPow] Warning: SentinelSDK not found, but continuing...")
            return True
            
        except Exception as e:
            debug_logger.log_info(f"[BrowserPow] Phase 2 error: {e}")
            return False
    
    async def get_pow_token(self) -> Optional[str]:
        """Get POW token by executing SentinelSDK in browser
        
        Uses default flow 'sora_2_create_task' and oai-did as seed.
        
        Returns:
            POW token string or None if failed
        """
        if not self._initialized or not self._tab:
            debug_logger.log_info("[BrowserPow] Not initialized, cannot get POW token")
            return None
        
        async with self._lock:
            try:
                # First check if we're still on sora page and SDK is available
                current_url = await self._tab.evaluate("window.location.href")
                debug_logger.log_info(f"[BrowserPow] Current URL: {current_url}")
                
                if "sora.chatgpt.com" not in str(current_url):
                    debug_logger.log_info("[BrowserPow] Not on sora page, navigating back...")
                    await self._tab.get("https://sora.chatgpt.com/")
                    await asyncio.sleep(3)
                
                # Check SDK availability
                sdk_available = await self._tab.evaluate("typeof window.SentinelSDK !== 'undefined'")
                debug_logger.log_info(f"[BrowserPow] SentinelSDK available: {sdk_available}")
                
                if not sdk_available:
                    debug_logger.log_info("[BrowserPow] SentinelSDK not available, waiting...")
                    for _ in range(10):
                        await asyncio.sleep(1)
                        sdk_available = await self._tab.evaluate("typeof window.SentinelSDK !== 'undefined'")
                        if sdk_available:
                            break
                
                if not sdk_available:
                    debug_logger.log_info("[BrowserPow] SentinelSDK still not available after waiting")
                    return None
                
                # Use default flow and oai-did as seed
                flow = "sora_2_create_task"
                seed = self._oai_did or ""
                
                # Get POW token (init was already done during startup)
                debug_logger.log_info(f"[BrowserPow] Getting POW token with flow={flow}...")
                
                # Execute SentinelSDK.token() - nodriver needs Promise to be awaited via a wrapper
                # Use a synchronous wrapper that sets result to window
                js_code = f'''
                    window.__sentinelResult = null;
                    window.__sentinelError = null;
                    window.__sentinelDone = false;
                    (async () => {{
                        try {{
                            const token = await window.SentinelSDK.token("{flow}", "{seed}");
                            window.__sentinelResult = token;
                        }} catch (e) {{
                            window.__sentinelError = e.message;
                        }} finally {{
                            window.__sentinelDone = true;
                        }}
                    }})();
                    "started"
                '''
                
                await self._tab.evaluate(js_code)
                
                # Poll for completion
                for _ in range(60):  # Wait up to 60 seconds
                    await asyncio.sleep(0.5)
                    done = await self._tab.evaluate("window.__sentinelDone")
                    if done:
                        break
                
                error = await self._tab.evaluate("window.__sentinelError")
                if error:
                    debug_logger.log_info(f"[BrowserPow] SentinelSDK error: {error}")
                    return None
                
                result = await self._tab.evaluate("window.__sentinelResult")
                
                if result:
                    # SentinelSDK.token() returns the COMPLETE token JSON with p, t, c, id, flow
                    # The 't' field is ALREADY processed through internal Ot() function
                    # So we just need to return it directly, no need to call _build_sentinel_token
                    import json
                    
                    # If it's already a string, validate and return
                    if isinstance(result, str):
                        try:
                            pow_token_data = json.loads(result)
                            # Log token info for debugging
                            p_len = len(pow_token_data.get('p', ''))
                            t_len = len(pow_token_data.get('t', ''))
                            c_len = len(pow_token_data.get('c', ''))
                            debug_logger.log_info(f"[BrowserPow] Token obtained: p_len={p_len}, t_len={t_len}, c_len={c_len}")
                            return result  # Return the original string
                        except:
                            debug_logger.log_info("[BrowserPow] Failed to parse SentinelSDK result as JSON")
                            return None
                    else:
                        # It's a dict, convert to JSON string
                        pow_token_data = result
                        p_len = len(pow_token_data.get('p', ''))
                        t_len = len(pow_token_data.get('t', ''))
                        c_len = len(pow_token_data.get('c', ''))
                        debug_logger.log_info(f"[BrowserPow] Token obtained: p_len={p_len}, t_len={t_len}, c_len={c_len}")
                        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))
                else:
                    debug_logger.log_info("[BrowserPow] POW token is empty")
                    return None
                    
            except Exception as e:
                debug_logger.log_info(f"[BrowserPow] POW token execution error: {e}")
                import traceback
                debug_logger.log_info(f"[BrowserPow] Traceback: {traceback.format_exc()}")
                return None
    
    async def handle_cf_challenge(self) -> bool:
        """Handle Cloudflare challenge by reinitializing browser
        
        Called when API returns 403 indicating CF challenge failure.
        
        Returns:
            True if reinitialization successful
        """
        async with self._reinit_lock:
            debug_logger.log_info("[BrowserPow] Reinitializing after CF challenge failure...")
            
            await self.close()
            
            # Wait longer before retrying to ensure cleanup
            await asyncio.sleep(3)
            
            return await self.initialize(headless=False)
    
    async def reinitialize(self) -> bool:
        """Alias for handle_cf_challenge for backward compatibility"""
        return await self.handle_cf_challenge()
    
    def _convert_list_to_dict(self, data):
        """Convert [[key, {type, value}], ...] format to {key: value, ...}
        
        Nodriver sometimes returns JS objects as lists of key-value pairs.
        This helper converts them back to Python dicts.
        """
        if not isinstance(data, list):
            return data
        
        result = {}
        for item in data:
            if isinstance(item, list) and len(item) >= 2:
                key = item[0]
                val_obj = item[1]
                
                if isinstance(val_obj, dict) and 'value' in val_obj:
                    # Simple value: {type: ..., value: ...}
                    result[key] = val_obj['value']
                elif isinstance(val_obj, list):
                    # Nested list - recursively convert
                    result[key] = self._convert_list_to_dict(val_obj)
                elif isinstance(val_obj, dict):
                    result[key] = val_obj
                else:
                    result[key] = val_obj
        return result

    async def fetch(self, url: str, method: str = "GET", headers: dict = None, body: dict = None, timeout: int = 30) -> dict:
        """Execute fetch in the browser context using polling pattern
        
        This executes the fetch API directly inside the browser, ensuring
        maximum request authenticity (TLS fingerprint, cookies, etc).
        
        Args:
            url: Target URL
            method: HTTP method (GET/POST)
            headers: Optional custom headers
            body: Optional JSON body (for POST)
            timeout: Request timeout in seconds
            
        Returns:
            Dict with status, statusText, headers, body, json (if parseable), or error
        """
        if not self._tab:
            raise RuntimeError("Browser tab not available")

        import json as json_mod
        import uuid

        # Prepare fetch options
        options = {
            "method": method,
            "headers": headers or {},
        }
        
        if body is not None:
            options["body"] = json_mod.dumps(body)

        serialized_options = json_mod.dumps(options)
        
        # Use a unique ID for this request
        req_id = f"req_{uuid.uuid4().hex}"
        
        script = f"""
        window.{req_id}_done = false;
        window.{req_id}_result = null;
        
        (async () => {{
            try {{
                const controller = new AbortController();
                const timeoutId = setTimeout(() => controller.abort(), {timeout * 1000});
                
                const response = await fetch("{url}", {{
                    ...{serialized_options},
                    signal: controller.signal
                }});
                
                clearTimeout(timeoutId);
                
                const text = await response.text();
                let jsonBody = null;
                try {{
                    jsonBody = JSON.parse(text);
                }} catch (e) {{}}

                window.{req_id}_result = {{
                    status: response.status,
                    statusText: response.statusText,
                    headers: Object.fromEntries(response.headers.entries()),
                    body: text,
                    json: jsonBody
                }};
            }} catch (err) {{
                window.{req_id}_result = {{
                    error: err.toString()
                }};
            }} finally {{
                window.{req_id}_done = true;
            }}
        }})();
        "started"
        """
        
        # Start execution
        await self._tab.evaluate(script)
        
        # Poll for completion
        start_time = asyncio.get_event_loop().time()
        while (asyncio.get_event_loop().time() - start_time) < (timeout + 5):
            is_done = await self._tab.evaluate(f"window.{req_id}_done")
            
            if is_done:
                result = await self._tab.evaluate(f"window.{req_id}_result")
                
                # Cleanup
                cleanup_js = f"delete window.{req_id}_done; delete window.{req_id}_result;"
                try:
                    await self._tab.evaluate(cleanup_js)
                except:
                    pass

                # Convert list result to dict if needed
                if isinstance(result, list):
                    result = self._convert_list_to_dict(result)
                    
                return result
            
            await asyncio.sleep(0.5)
            
        return {"error": "Timeout polling for fetch result"}

    async def close(self):
        """Close browser and cleanup resources"""
        self._initialized = False
        
        if self._browser:
            try:
                # Try to stop gracefully
                self._browser.stop()
                # Give it time to cleanup
                await asyncio.sleep(1)
            except Exception as e:
                debug_logger.log_info(f"[BrowserPow] Error stopping browser: {e}")
            finally:
                self._browser = None
        
        self._tab = None
        self._page = None
        # Keep oai_did and cf_clearance for potential reuse
        debug_logger.log_info("[BrowserPow] Browser closed")
    
    def get_cookies_header(self) -> str:
        """Get cookie header string for API requests
        
        Returns combined cookies from browser session
        """
        cookies = []
        if self._oai_did:
            cookies.append(f"oai-did={self._oai_did}")
        if self._cf_clearance:
            cookies.append(f"cf_clearance={self._cf_clearance}")
        return "; ".join(cookies)


# Global singleton instance
_browser_pow_manager: Optional[BrowserPowManager] = None
_browser_pow_manager_lock = asyncio.Lock()


async def get_browser_pow_manager(proxy_url: Optional[str] = None) -> Optional[BrowserPowManager]:
    """Get or create global BrowserPowManager instance
    
    Args:
        proxy_url: Optional proxy URL for browser
        
    Returns:
        BrowserPowManager instance or None if not available
    """
    global _browser_pow_manager
    
    if not NODRIVER_AVAILABLE:
        return None
    
    async with _browser_pow_manager_lock:
        if _browser_pow_manager is None:
            # Use persistent profile directory
            import os
            profile_dir = os.path.join(os.getcwd(), ".browser_profile")
            if not os.path.exists(profile_dir):
                os.makedirs(profile_dir)
            debug_logger.log_info(f"[BrowserPow] Using persistent profile: {profile_dir}")
            
            _browser_pow_manager = BrowserPowManager(proxy_url, user_data_dir=profile_dir)
            
            # Get headless setting from config
            headless = getattr(config, 'browser_pow_headless', True)
            
            # Initialize browser
            success = await _browser_pow_manager.initialize(headless=headless)
            if not success:
                _browser_pow_manager = None
                return None
        
        return _browser_pow_manager


async def close_browser_pow_manager():
    """Close and cleanup global BrowserPowManager"""
    global _browser_pow_manager
    
    async with _browser_pow_manager_lock:
        if _browser_pow_manager:
            await _browser_pow_manager.close()
            _browser_pow_manager = None
