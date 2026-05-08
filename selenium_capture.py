"""
Full-page screenshot using Selenium + Chrome (ChromeDriver via webdriver-manager).

Env:
  SELENIUM_HEADLESS=1 — hide browser (default: **visible** Chrome window on your machine)
  SELENIUM_POST_NAV_DELAY_MS — wait after load before screenshot (default 400)
  SELENIUM_PAGE_LOAD_TIMEOUT_SEC — max seconds for navigation (default 45)
  CAPTURE_LOCAL_DIR — folder under this repo for saved PNGs (default: captures)
  SELENIUM_SCROLL_BOTTOM_PAUSE_MS — ms to wait at page bottom after each pass (default 800) so lazy data loads
  SELENIUM_SCROLL_MAX_PASSES — max full-page scroll rounds before screenshot (default 3)
  SELENIUM_NO_SANDBOX — 1/true to pass --no-sandbox (default: on for Linux only; often required in Docker/ECS)

S3 (optional — if AWS_S3_BUCKET is set, PNG is uploaded and public_url is returned to Nest):
  AWS_REGION, AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_S3_BUCKET
  S3_OBJECT_ACL=public-read — optional; buckets with ACLs off ignore this (see AWS bucket policy example in task-backend repo)
  S3_PRESIGNED_EXPIRES_SECONDS — default 604800 (7d). After upload, the API returns a presigned GET URL so private objects open in the app.
  S3_USE_CANONICAL_OBJECT_URL=1 — if set, return plain https://bucket.../key (only if your bucket policy allows public GetObject)

Full-page capture uses Chrome DevTools (captureBeyondViewport) — entire scroll height like a long
mobile screenshot, not only the visible viewport. The page is scrolled first to help lazy-loaded content.
"""

from __future__ import annotations

import base64
import ipaddress
import logging
import os
import sys
import time
import uuid
from urllib.parse import urlparse

log = logging.getLogger("task_ai.selenium")


def _repo_root() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def _selenium_headless() -> bool:
    v = os.getenv("SELENIUM_HEADLESS", "").strip().lower()
    return v in ("1", "true", "yes", "on")


def _chrome_disable_sandbox() -> bool:
    """Docker/ECS/Linux often need this or Chrome exits before a session is created."""
    v = os.getenv("SELENIUM_NO_SANDBOX", "").strip().lower()
    if v in ("0", "false", "no", "off"):
        return False
    if v in ("1", "true", "yes", "on"):
        return True
    return sys.platform.startswith("linux")


def _post_nav_delay_ms() -> int:
    raw = os.getenv("SELENIUM_POST_NAV_DELAY_MS", "400").strip()
    try:
        n = int(raw)
    except ValueError:
        return 400
    return max(0, min(n, 5000))


def _page_load_timeout_sec() -> int:
    raw = os.getenv("SELENIUM_PAGE_LOAD_TIMEOUT_SEC", "45").strip()
    try:
        n = int(raw)
    except ValueError:
        return 45
    return max(5, min(n, 120))


def _scroll_bottom_pause_ms() -> int:
    raw = os.getenv("SELENIUM_SCROLL_BOTTOM_PAUSE_MS", "800").strip()
    try:
        n = int(raw)
    except ValueError:
        return 800
    return max(200, min(n, 8000))


def _scroll_max_passes() -> int:
    raw = os.getenv("SELENIUM_SCROLL_MAX_PASSES", "3").strip()
    try:
        n = int(raw)
    except ValueError:
        return 3
    return max(1, min(n, 6))


# Runs in browser after full-page scroll so lazy-loaded price/reviews are present.
# Best-effort: Amazon + generic e-commerce / JSON-LD Product.
_EXTRACT_PAGE_FACTS_JS = r"""
return (function () {
  var clamp = function (s, n) {
    return String(s == null ? "" : s).replace(/\s+/g, " ").trim().slice(0, n);
  };
  var pickText = function (sel) {
    var el = document.querySelector(sel);
    return el ? clamp(el.innerText || el.textContent, 2000) : "";
  };
  var out = {
    page_title: clamp(document.title, 500),
    hostname: clamp(location.hostname, 200),
    h1: "",
    meta_description: "",
    og_title: "",
    og_description: "",
    product_title: "",
    prices: [],
    list_or_was_price: "",
    deal_badge: "",
    rating_text: "",
    review_count: "",
    unit_sales_recent: "",
    availability: "",
    bullet_points: [],
    description_snippet: "",
    top_customer_reviews: [],
    json_ld_products: [],
  };
  var md = document.querySelector('meta[name="description"]');
  if (md) out.meta_description = clamp(md.getAttribute("content"), 1200);
  var ogt = document.querySelector('meta[property="og:title"],meta[name="og:title"]');
  if (ogt) out.og_title = clamp(ogt.getAttribute("content"), 500);
  var ogd = document.querySelector('meta[property="og:description"],meta[name="og:description"]');
  if (ogd) out.og_description = clamp(ogd.getAttribute("content"), 1200);
  var h1 = document.querySelector("h1");
  if (h1) out.h1 = clamp(h1.innerText, 600);

  try {
    var scripts = document.querySelectorAll('script[type="application/ld+json"]');
    var maxP = 2;
    for (var si = 0; si < scripts.length && out.json_ld_products.length < maxP; si++) {
      var raw = (scripts[si].textContent || "").trim();
      if (!raw) continue;
      var j;
      try { j = JSON.parse(raw); } catch (e1) { continue; }
      var stack = Array.isArray(j) ? j : [j];
      for (var k = 0; k < stack.length && out.json_ld_products.length < maxP; k++) {
        var item = stack[k];
        if (!item || typeof item !== "object") continue;
        var t = item["@type"];
        var isProd = t === "Product" || (Array.isArray(t) && t.indexOf("Product") >= 0);
        if (!isProd) continue;
        var desc = item.description;
        if (typeof desc !== "string") desc = "";
        var offers = item.offers;
        var offerStr = "";
        try {
          offerStr = typeof offers === "object" && offers !== null
            ? JSON.stringify(offers).slice(0, 800)
            : String(offers || "").slice(0, 400);
        } catch (e2) { offerStr = ""; }
        out.json_ld_products.push({
          name: clamp(item.name, 400),
          sku: clamp(item.sku || item.gtin13 || "", 80),
          brand: clamp(item.brand && (item.brand.name || item.brand), 120),
          description: clamp(desc, 1500),
          aggregateRating: item.aggregateRating
            ? {
                ratingValue: item.aggregateRating.ratingValue,
                reviewCount: item.aggregateRating.reviewCount,
                ratingCount: item.aggregateRating.ratingCount,
              }
            : null,
          offers: offerStr,
        });
      }
    }
  } catch (e3) {}

  var host = (location.hostname || "").toLowerCase();
  var isAmazon = host.indexOf("amazon") >= 0;

  if (isAmazon) {
    var pt = document.querySelector(
      "#productTitle, span#productTitle, #productTitle_feature_div h1 span, h1.a-size-base-plus"
    );
    if (pt) out.product_title = clamp(pt.innerText, 600);

    var seenPrice = {};
    document.querySelectorAll(".a-price .a-offscreen, span.a-price.a-text-price .a-offscreen").forEach(function (el) {
      var t = clamp(el.innerText || el.textContent, 80);
      if (t && !seenPrice[t]) {
        seenPrice[t] = 1;
        out.prices.push(t);
      }
    });
    if (out.prices.length > 8) out.prices = out.prices.slice(0, 8);

    out.list_or_was_price = pickText(
      ".basisPrice .a-offscreen, .a-size-small.a-color-price .a-offscreen, .a-text-price .a-offscreen"
    );
    out.deal_badge = pickText(
      ".savingsPercentage, #dealBadge_feature_div .a-size-base, .a-size-large.a-color-price.savingsPercentage"
    );

    var acr = document.querySelector("#acrPopover, #acrCustomerReviewLink, [data-hook=\"average-star-rating\"]");
    if (acr) out.rating_text = clamp(acr.getAttribute("title") || acr.innerText, 200);
    var rv = document.querySelector("#acrCustomerReviewText, [data-hook=\"total-review-count\"]");
    if (rv) out.review_count = clamp(rv.innerText, 120);

    var bought = document.querySelector(
      "#social-proofing-faceout-title-tk_bought, [data-faceoutkataname=\"generalFaceout\"] .a-size-base"
    );
    if (bought) out.unit_sales_recent = clamp(bought.innerText, 200);

    var avail = document.querySelector("#availability .a-size-medium, #availability span");
    if (avail) out.availability = clamp(avail.innerText, 200);

    document.querySelectorAll("#feature-bullets .a-list-item, #featurebullets_feature_div li").forEach(function (li, idx) {
      if (idx >= 14) return;
      var line = clamp(li.innerText, 400);
      if (line) out.bullet_points.push(line);
    });

    var descEl = document.querySelector(
      "#productDescription, #productDescription_feature_div, #aplus, #aplus_feature_div"
    );
    if (descEl) out.description_snippet = clamp(descEl.innerText, 3500);

    document.querySelectorAll("[data-hook=\"review-collapsed\"], .review .a-row.a-spacing-small.review-data, #customer-reviews_feature_div .a-section.review").forEach(function (rvw, idx) {
      if (idx >= 4) return;
      var body = rvw.querySelector("[data-hook=\"review-body\"] span, .review-text, .a-expander-content");
      var head = rvw.querySelector(".a-profile-content, a.a-size-base.a-link-normal");
      var txt = clamp((head ? head.innerText + " — " : "") + (body ? body.innerText : rvw.innerText), 700);
      if (txt.length > 40) out.top_customer_reviews.push(txt);
    });
  } else {
    out.product_title = out.h1 || out.og_title;
    document.querySelectorAll("[itemprop=\"price\"], [class*=\"price\"], .price, .ProductPrice").forEach(function (el, idx) {
      if (idx > 12) return;
      var t = clamp(el.innerText || el.getAttribute("content"), 80);
      if (!t) return;
      var hasSym = t.indexOf("$") >= 0 || t.indexOf("€") >= 0 || t.indexOf("£") >= 0 || t.indexOf("¥") >= 0;
      if ((hasSym || /\d/.test(t)) && out.prices.indexOf(t) < 0) out.prices.push(t);
    });
    var main = document.querySelector("main, article, [role=\"main\"], .product, #content");
    if (main) out.description_snippet = clamp(main.innerText, 3000);
  }

  if (!out.product_title) out.product_title = out.og_title || out.page_title;
  return out;
})();
"""


def _extract_page_facts(driver) -> dict:
    try:
        raw = driver.execute_script(_EXTRACT_PAGE_FACTS_JS)
        if not isinstance(raw, dict):
            return {}
        return _trim_page_extract(raw)
    except Exception as e:
        log.warning("[Selenium] DOM extract failed: %s", e)
        return {}


def _trim_page_extract(d: dict, max_json_chars: int = 14_000) -> dict:
    import json

    def shrink(obj: dict) -> None:
        sn = obj.get("description_snippet")
        if isinstance(sn, str) and len(sn) > 2800:
            obj["description_snippet"] = sn[:2800] + "…"
        bullets = obj.get("bullet_points")
        if isinstance(bullets, list) and len(bullets) > 16:
            obj["bullet_points"] = bullets[:16]
        revs = obj.get("top_customer_reviews")
        if isinstance(revs, list) and len(revs) > 5:
            obj["top_customer_reviews"] = revs[:5]

    shrink(d)
    s = json.dumps(d, ensure_ascii=False)
    if len(s) <= max_json_chars:
        return d
    d = dict(d)
    d["description_snippet"] = (
        (d.get("description_snippet") or "")[:1800] + "…"
        if isinstance(d.get("description_snippet"), str)
        else ""
    )
    shrink(d)
    s2 = json.dumps(d, ensure_ascii=False)
    if len(s2) > max_json_chars:
        d["description_snippet"] = "…truncated…"
        d["top_customer_reviews"] = (d.get("top_customer_reviews") or [])[:2]
    return d


def is_safe_capture_url(raw: str) -> bool:
    """Block private IPs and non-http(s) schemes (SSRF mitigation)."""
    raw = raw.strip()
    if not raw:
        return False
    try:
        parsed = urlparse(raw)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.hostname
    if not host:
        return False
    host_lower = host.lower()
    if host_lower in ("localhost", "0.0.0.0") or host_lower.endswith(".localhost"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
        ):
            return False
    except ValueError:
        pass
    if ":" in host and "." not in host:
        return False
    return True


def _try_upload_s3_png(png: bytes) -> str | None:
    bucket = os.getenv("AWS_S3_BUCKET", "").strip()
    if not bucket:
        log.info("[S3] AWS_S3_BUCKET not set — skipping upload; Nest can store from base64.")
        return None
    region = os.getenv("AWS_REGION", "us-east-1").strip() or "us-east-1"
    try:
        import boto3
    except ImportError as e:
        log.warning("[S3] boto3 not installed: %s", e)
        return None
    from botocore.exceptions import ClientError

    key = f"page-captures/selenium/{uuid.uuid4().hex}.png"
    log.info("[S3] Uploading PNG to s3://%s/%s …", bucket, key)
    client = boto3.client("s3", region_name=region)
    acl = (os.getenv("S3_OBJECT_ACL", "") or "").strip().lower()
    put_kw: dict = {
        "Bucket": bucket,
        "Key": key,
        "Body": png,
        "ContentType": "image/png",
    }
    if acl == "public-read":
        put_kw["ACL"] = "public-read"
    try:
        client.put_object(**put_kw)
    except ClientError as e:
        code = (e.response.get("Error") or {}).get("Code", "")
        if put_kw.get("ACL") and code in (
            "AccessControlListNotSupported",
            "InvalidRequest",
        ):
            log.warning(
                "[S3] %s — retrying PutObject without ACL (object will be private). "
                "A presigned GET URL is returned by default so the app can still load the image. "
                "Optionally add s3:GetObject on arn:aws:s3:::%s/page-captures/* for plain public URLs.",
                code,
                bucket,
            )
            put_kw.pop("ACL", None)
            client.put_object(**put_kw)
        else:
            raise

    canonical = f"https://{bucket}.s3.{region}.amazonaws.com/{key}"
    use_canonical = os.getenv("S3_USE_CANONICAL_OBJECT_URL", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    if use_canonical:
        log.info("[S3] Upload complete (canonical URL; ensure bucket allows public GetObject): %s", canonical)
        return canonical

    raw_exp = os.getenv("S3_PRESIGNED_EXPIRES_SECONDS", "604800").strip()
    try:
        expires = int(raw_exp)
    except ValueError:
        expires = 604800
    # SigV4 presigned URLs are commonly capped at 7 days for many credential types.
    expires = max(300, min(expires, 604800))

    try:
        presigned = client.generate_presigned_url(
            "get_object",
            Params={"Bucket": bucket, "Key": key},
            ExpiresIn=expires,
        )
        log.info(
            "[S3] Upload complete. Returning presigned GET URL (private object OK; expires in %d s). Object: %s",
            expires,
            canonical,
        )
        return presigned
    except Exception as e:
        log.warning(
            "[S3] Could not generate presigned URL (%s); returning canonical URL (may show AccessDenied until you add a bucket policy).",
            e,
        )
        return canonical


def _document_scroll_height(driver) -> int:
    h = driver.execute_script(
        "return Math.max("
        "document.body.scrollHeight, document.documentElement.scrollHeight,"
        "document.body.offsetHeight, document.documentElement.offsetHeight"
        ");"
    )
    if not isinstance(h, (int, float)) or h < 200:
        return 0
    return int(h)


def _scroll_full_page(driver) -> None:
    """
    Scroll from top to the **true bottom** (and repeat if the page grows), wait so lazy
    images/API data can load, then return to top before screenshot.
    """
    pause_ms = _scroll_bottom_pause_ms()
    max_passes = _scroll_max_passes()
    try:
        for pass_idx in range(max_passes):
            sh = _document_scroll_height(driver)
            if sh < 400:
                log.info("[Selenium] Short page (%d px); minimal scroll.", sh)
                driver.execute_script("window.scrollTo(0, document.documentElement.scrollHeight);")
                time.sleep(pause_ms / 1000.0)
                break

            # Smaller steps → more time in view for lazy-loaded sections.
            step = max(220, min(480, max(280, sh // 16)))
            log.info(
                "[Selenium] Scroll pass %d/%d — full height ~%d px, stepping down to **end of page** for lazy load.",
                pass_idx + 1,
                max_passes,
                sh,
            )
            y = 0
            while y <= sh:
                driver.execute_script(
                    "window.scrollTo(0, Math.min(arguments[0], arguments[1]));",
                    y,
                    sh,
                )
                time.sleep(0.05)
                y += step

            # Hard snap to absolute bottom (some layouts need this for last pixels / footers).
            driver.execute_script("window.scrollTo(0, document.documentElement.scrollHeight);")
            time.sleep(pause_ms / 1000.0)
            log.info(
                "[Selenium] Paused %d ms at bottom (SELENIUM_SCROLL_BOTTOM_PAUSE_MS) so data below fold can load.",
                pause_ms,
            )

            new_sh = _document_scroll_height(driver)
            if new_sh <= sh + 50:
                log.info(
                    "[Selenium] Document height stable (%d px); finished scrolling to end.",
                    new_sh,
                )
                break
            log.info(
                "[Selenium] Page grew after scroll (%d → %d px); repeating scroll to new end.",
                sh,
                new_sh,
            )
            time.sleep(0.2)

        # One more bottom settle, then top for capture (CDP still captures full document).
        driver.execute_script("window.scrollTo(0, document.documentElement.scrollHeight);")
        time.sleep(min(400, pause_ms) / 1000.0)
        log.info("[Selenium] Returning scroll to top before full-page screenshot.")
        driver.execute_script("window.scrollTo(0, 0);")
        time.sleep(0.28)
    except Exception as e:
        log.debug("[Selenium] Full-page scroll helper: %s", e)


def _document_pixel_size(driver) -> tuple[int, int]:
    """Best-effort full content width/height for fallback window capture."""
    size = driver.execute_script(
        """
        const de = document.documentElement;
        const b = document.body;
        const w = Math.max(
            de.scrollWidth, b.scrollWidth, de.offsetWidth, b.offsetWidth, de.clientWidth
        );
        const h = Math.max(
            de.scrollHeight, b.scrollHeight, de.offsetHeight, b.offsetHeight,
            de.clientHeight, b.scrollHeight
        );
        return [Math.min(Math.max(w, 320), 8192), Math.min(Math.max(h, 400), 32000)];
        """
    )
    if isinstance(size, (list, tuple)) and len(size) == 2:
        return int(size[0]), int(size[1])
    return 1280, 2400


def _screenshot_full_page_png(driver) -> bytes:
    """
    Prefer CDP full-page capture (entire scrollable page, like a long mobile screenshot).
    Fallback: resize window to document height + WebDriver screenshot.
    """
    png = _screenshot_full_page_cdp(driver)
    if png is not None:
        log.info(
            "[Selenium] Used Chrome DevTools full-page capture (captureBeyondViewport), %d KB.",
            len(png) // 1024,
        )
        return png

    w, h = _document_pixel_size(driver)
    log.info(
        "[Selenium] CDP unavailable or failed — fallback: resizing window to %dx%d for one-shot capture.",
        w,
        h,
    )
    driver.set_window_size(w, h)
    time.sleep(0.12)
    raw = driver.get_screenshot_as_png()
    if not raw or len(raw) < 100:
        raise RuntimeError("Screenshot bytes empty or too small (fallback)")
    log.info("[Selenium] Fallback screenshot: %d KB.", len(raw) // 1024)
    return raw


def _screenshot_full_page_cdp(driver) -> bytes | None:
    """Chrome only: PNG of the full scrollable page (not just the viewport)."""
    try:
        result = driver.execute_cdp_cmd(
            "Page.captureScreenshot",
            {
                "format": "png",
                "captureBeyondViewport": True,
                "fromSurface": True,
            },
        )
        data = result.get("data")
        if not data:
            return None
        out = base64.b64decode(data)
        return out if len(out) > 100 else None
    except Exception as e:
        log.warning("[Selenium] CDP Page.captureScreenshot failed: %s", e)
        return None


def _save_png_to_local_repo(png: bytes, url: str) -> str | None:
    """Write PNG under `<repo>/CAPTURE_LOCAL_DIR/` (default captures/). Returns relative path."""
    sub = (os.getenv("CAPTURE_LOCAL_DIR", "captures") or "captures").strip().strip("/\\")
    if not sub:
        sub = "captures"
    out_dir = os.path.join(_repo_root(), sub)
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as e:
        log.warning("[Local] Could not create capture directory %s: %s", out_dir, e)
        return None
    try:
        host = urlparse(url).hostname or "page"
    except Exception:
        host = "page"
    safe_host = "".join(c if c.isalnum() or c in "-." else "_" for c in host)[:80]
    ts = time.strftime("%Y%m%d_%H%M%S")
    name = f"{ts}_{safe_host}_{uuid.uuid4().hex[:8]}.png"
    abs_path = os.path.join(out_dir, name)
    try:
        with open(abs_path, "wb") as f:
            f.write(png)
    except OSError as e:
        log.warning("[Local] Could not write %s: %s", abs_path, e)
        return None
    rel = f"{sub}/{name}".replace("\\", "/")
    log.info("[Local] Screenshot saved in task-ai-backend: %s", abs_path)
    return rel


def capture_url_to_png(url: str) -> tuple[bytes, str | None, str | None, dict]:
    """
    Open URL in Chrome via Selenium, full-page PNG bytes, optional S3 URL, optional local relative path,
    and a JSON-serializable dict of extracted product/page text (for LLM context).
    """
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service
    from webdriver_manager.chrome import ChromeDriverManager

    headless = _selenium_headless()
    delay_ms = _post_nav_delay_ms()
    timeout_sec = _page_load_timeout_sec()

    try:
        host = urlparse(url).hostname or "(unknown host)"
    except Exception:
        host = "(parse error)"

    log.info("[Selenium] Step 1/6: Building Chrome options (headless=%s).", headless)
    if not headless:
        log.info(
            "[Selenium] **Visible browser** — a Chrome window will open on this machine so you can watch the page load."
        )
    opts = Options()
    chrome_bin = os.getenv("CHROME_BIN", "").strip()
    if chrome_bin:
        opts.binary_location = chrome_bin
        # Required for Chromium inside Docker / many Linux servers.
        opts.add_argument("--no-sandbox")
        opts.add_argument("--disable-setuid-sandbox")
    if headless:
        opts.add_argument("--headless=new")
    else:
        # Keep window on-screen (macOS / multi-monitor friendly).
        opts.add_argument("--window-position=80,80")
    opts.add_argument("--window-size=1280,900")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--no-first-run")
    opts.add_argument("--no-default-browser-check")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-extensions")
    if _chrome_disable_sandbox():
        opts.add_argument("--no-sandbox")
        opts.add_argument("--disable-setuid-sandbox")

    chromedriver_path = os.getenv("CHROMEDRIVER_PATH", "").strip()
    if chromedriver_path:
        log.info("[Selenium] Step 2/6: Starting ChromeDriver (system: %s).", chromedriver_path)
        service = Service(chromedriver_path)
    else:
        log.info("[Selenium] Step 2/6: Starting ChromeDriver (webdriver-manager)…")
        service = Service(ChromeDriverManager().install())
    driver = webdriver.Chrome(service=service, options=opts)
    try:
        if not headless:
            try:
                driver.maximize_window()
                log.info("[Selenium] Window maximized so the automated browser is easy to see.")
            except Exception as e:
                log.debug("[Selenium] maximize_window skipped: %s", e)
        driver.set_page_load_timeout(timeout_sec)
        log.info(
            "[Selenium] Step 3/6: Navigating to URL (timeout %ds). Host: %s",
            timeout_sec,
            host,
        )
        driver.get(url)

        if delay_ms > 0:
            log.info(
                "[Selenium] Waiting %dms after load (SELENIUM_POST_NAV_DELAY_MS).",
                delay_ms,
            )
            time.sleep(delay_ms / 1000.0)

        log.info("[Selenium] Step 4/6: Scrolling the full page (lazy-load / long content).")
        _scroll_full_page(driver)

        log.info("[Selenium] Step 4b/6: Extracting visible product/page facts for LLM (DOM + JSON-LD).")
        page_extract = _extract_page_facts(driver)

        log.info(
            "[Selenium] Step 5/6: Capturing **entire webpage** (CDP long screenshot, not viewport-only)."
        )
        png = _screenshot_full_page_png(driver)
        size_kb = len(png) / 1024.0
        log.info("[Selenium] Step 6/6: Full-page screenshot done: %.1f KB.", size_kb)

        # Repo `captures/` folder disabled — PNG still returned in-memory + optional S3.
        # local_rel = _save_png_to_local_repo(png, url)
        local_rel = None
        public_url = _try_upload_s3_png(png)
        return png, public_url, local_rel, page_extract
    finally:
        log.info("[Selenium] Quitting Chrome.")
        driver.quit()
        log.info("[Selenium] Browser closed.")
