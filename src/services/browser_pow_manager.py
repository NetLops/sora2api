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
    
    def __init__(self, proxy_url: Optional[str] = None):
        self._proxy_url = proxy_url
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
                debug_logger.log_info(f"[BrowserPow] Launch options: headless={headless}")
                self._browser = await nodriver.start(
                    headless=False if '--headless=new' in browser_args else headless,
                    browser_args=browser_args,
                    lang="en-US"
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
                    debug_logger.log_info("[BrowserPow] POW token obtained successfully")
                    return result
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
            _browser_pow_manager = BrowserPowManager(proxy_url)
            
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
