import asyncio
import io
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import httpx
from PIL import Image
from pydantic import BaseModel, Field
from pydantic_ai import Agent

from app.core.config import settings
from app.core.cost_control import cost_tracker
from app.services.search.router import MultiSearchRouter

_UA = {"User-Agent": "ApplyAI/1.0 (https://github.com/apply-ai)"}
_BROWSER_UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}


@dataclass
class VerifiedUniversityHeader:
    official_name: str
    city: str = ""
    country: str = ""
    official_domain: str = ""
    homepage_url: str = ""
    logo_url: str = ""
    logo_path: str = ""
    logo_verified: bool = False
    address: str = ""
    postal_code: str = ""
    phone: str = ""
    uni_email: str = ""
    header_details: dict[str, str] = field(default_factory=dict)


class UniversityContactInfo(BaseModel):
    address: str = Field(default="", description="Official English street/campus address only, e.g. 'Pasdaran Blvd, Sanandaj, Iran'. Empty if not in snippets.")
    postal_code: str = Field(default="", description="Official postal/ZIP code if shown in snippets, else empty.")
    phone: str = Field(default="", description="Official university phone number with country code if shown in snippets, else empty.")
    uni_email: str = Field(default="", description="Official general university contact email if shown in snippets, else empty.")


def _is_logo_filename(url_or_name: str) -> bool:
    """Return True only when a URL or filename clearly refers to a university logo/seal/crest and not a campus/banner photo."""
    low = url_or_name.lower()
    bad = ("commons-logo", "wikidata", "wikipedia", "wikiquote", "wikinews", "wikisource", "wiktionary", "mediawiki", "flag_of", "campus", "building", "stadium", "header", "banner", "slider")
    if any(b in low for b in bad):
        return False
    good = ("logo", "seal", "emblem", "crest", "coat_of_arms", "arms", "arm", "brand", "mark", "آرم")
    return any(g in low for g in good)


def verify_image_bytes(raw_bytes: bytes, min_width: int = 64) -> bool:
    """Deterministically verify image format, dimensions, and aspect ratio using Pillow (0 LLM)."""
    if not raw_bytes or len(raw_bytes) < 100:
        return False
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img.verify()
        with Image.open(io.BytesIO(raw_bytes)) as img2:
            w, h = img2.size
            if w < min_width or h < 32:
                return False
            ratio = w / float(h)
            return 0.3 <= ratio <= 3.5
    except Exception:
        return False


def _extract_logo_candidates(html: str, base_url: str) -> list[str]:
    """Extract candidate <img> logo/seal URLs from official homepage HTML (excluding og:image, banners, headers, SVGs)."""
    candidates: list[str] = []
    for tag in re.findall(r"<img\b[^>]*>", html, flags=re.IGNORECASE):
        src_m = re.search(r'\bsrc=["\']([^"\']+)["\']', tag, flags=re.IGNORECASE)
        if not src_m:
            continue
        raw_src = src_m.group(1).replace("&amp;", "&").strip()
        if not raw_src or raw_src.startswith("data:"):
            continue
        attrs_text = f"{raw_src} {tag}"
        full = urljoin(base_url, raw_src)
        low = full.lower()
        if ".svg" in low:
            continue
        if any(b in low for b in ("header", "banner", "slider", "campus", "bg", "background")):
            continue
        if re.search(r"(?:logo|seal|emblem|crest|arm|brand|آرم)", attrs_text, flags=re.IGNORECASE):
            if full not in candidates:
                candidates.append(full)
    return candidates


async def _safe_get(client: httpx.AsyncClient, url: str, **kwargs) -> httpx.Response | None:
    try:
        return await client.get(url, **kwargs)
    except Exception:
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=True, verify=False) as insecure:
                return await insecure.get(url, **kwargs)
        except Exception:
            return None


def _extract_contact_regex(snippets_blob: str) -> tuple[str, str, str, str]:
    address = ""
    postal = ""
    phone = ""
    email = ""

    m_addr = re.search(
        r"(?:Address|Location)\s*:\s*([^\n|]{8,120}?)(?=\s*(?:Postal\s*Code|ZIP|Phone|Tel|Fax|Email|Return|$))",
        snippets_blob,
        re.IGNORECASE,
    )
    if m_addr:
        address = m_addr.group(1).strip(" ,;-")

    m_post = re.search(r"(?:Postal\s*Code|ZIP(?:\s*Code)?|کد\s*پستی)\s*[:：]?\s*(\d[\d\-]{3,13})", snippets_blob, re.IGNORECASE)
    if m_post:
        postal = m_post.group(1).strip(" -")

    m_phone = re.search(
        r"(?:Phone(?:\s*Number)?|Tel(?:ephone)?|تلفن)\s*[:：]?\s*(\+?[\d][\d\s\-()]{6,22})",
        snippets_blob,
        re.IGNORECASE,
    )
    if m_phone:
        phone = m_phone.group(1).strip(" ,;-")

    m_mail = re.search(r"\b([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b", snippets_blob)
    if m_mail:
        email = m_mail.group(1).strip()

    return address, postal, phone, email


async def _fetch_university_contact(
    official_name: str,
    city: str,
    user_id: str = "default",
) -> tuple[str, str, str, str]:
    """Search official contact page snippets for address, postal code, phone number, and general email."""
    try:
        q = f"{official_name} {city} address phone postal code".strip()
        hits = await MultiSearchRouter().search(q, max_results=4)
        if not hits:
            return "", "", "", ""
        blob = "\n".join(f"{h.title} | {h.url}\n{h.snippet}" for h in hits)
        address, postal, phone, email = _extract_contact_regex(blob)

        needs_llm = (not address or not phone or (address and not address.isascii()))
        if needs_llm and (settings.openai_api_key or settings.gemini_api_key):
            try:
                cost_tracker.check_budget(user_id)
                agent = Agent(
                    settings.llm_default_model,
                    output_type=UniversityContactInfo,
                    system_prompt=(
                        "Extract the university's official street address (in English), postal code, phone number, and general contact email "
                        "STRICTLY from the provided search snippets. Translate Persian address labels to clean English if present. Never invent fields not supported by the snippets."
                    ),
                )
                res = await agent.run(f"University: {official_name} ({city})\nSearch Snippets:\n{blob[:2500]}")
                u = res.usage
                cost_tracker.record_usage(user_id, settings.llm_default_model, u.input_tokens or 0, u.output_tokens or 0)
                out = res.output
                address = out.address or address
                postal = out.postal_code or postal
                phone = out.phone or phone
                email = out.uni_email or email
            except Exception:
                pass
        return address, postal, phone, email
    except Exception:
        return "", "", "", ""


async def fetch_and_verify_university_header(
    university_name: str,
    uni_slug: str,
    client: httpx.AsyncClient | None = None,
    user_id: str = "default",
) -> VerifiedUniversityHeader:
    """
    Zero/Low-LLM university header, emblem/logo verifier, and contact lookup:
    1. Query OpenAlex Institutions for official name, city, country, homepage URL, and Wikidata ID.
    2. Gather real seal/logo candidates ONLY (never campus photos):
       Priority 1: Wikidata P154 (logo) / P94 (coat of arms)
       Priority 2: Official homepage <img> tags matching logo/seal/emblem/crest
       Priority 3: Wikipedia prop=images (enwiki + Wikidata sitelinks) filtered to logo/seal filenames
    3. Verify image bytes via Pillow, resize to <=320px PNG, and cache locally in data/logos/<uni_slug>.png.
    4. Lookup official campus address, postal code, and phone number in parallel.
    """
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=10.0, follow_redirects=True, headers=_UA)

    header = VerifiedUniversityHeader(official_name=university_name)
    try:
        resp = await client.get(
            "https://api.openalex.org/institutions",
            params={"search": university_name, "per-page": 1, "mailto": settings.openalex_email},
        )
        if resp.status_code == 200:
            results = resp.json().get("results", [])
            if results:
                inst = results[0]
                geo = inst.get("geo") or {}
                header.official_name = inst.get("display_name") or university_name
                header.city = geo.get("city") or ""
                header.country = geo.get("country") or ""
                header.homepage_url = inst.get("homepage_url") or ""
                if header.homepage_url:
                    header.official_domain = urlparse(header.homepage_url).netloc

                # Start contact lookup concurrently with logo resolution
                contact_task = asyncio.create_task(
                    _fetch_university_contact(header.official_name, header.city, user_id=user_id)
                )

                candidates: list[str] = []
                sitelinks: list[tuple[str, str]] = [("en", header.official_name)]

                # Priority 1: Wikidata P154 (logo) and P94 (coat of arms)
                wd_url = (inst.get("ids") or {}).get("wikidata") or ""
                wd_id = wd_url.rstrip("/").split("/")[-1] if wd_url else ""
                if wd_id:
                    wd_resp = await _safe_get(client, f"https://www.wikidata.org/wiki/Special:EntityData/{wd_id}.json", headers=_UA)
                    if wd_resp and wd_resp.status_code == 200:
                        ent = (wd_resp.json().get("entities") or {}).get(wd_id) or {}
                        claims = ent.get("claims") or {}
                        for prop in ("P154", "P94"):
                            for cl in claims.get(prop, []):
                                fname = (cl.get("mainsnak") or {}).get("datavalue", {}).get("value")
                                if isinstance(fname, str) and fname:
                                    candidates.append(f"https://commons.wikimedia.org/wiki/Special:FilePath/{quote(fname)}?width=320")
                        raw_links = ent.get("sitelinks") or {}
                        for key, sl in raw_links.items():
                            if key.endswith("wiki") and key not in ("commonswiki", "wikidatawiki"):
                                wlang = key[:-4]
                                wtitle = sl.get("title") or ""
                                if wlang and wtitle and (wlang, wtitle) not in sitelinks:
                                    sitelinks.append((wlang, wtitle))

                # Priority 2: Official homepage <img> logo tags
                if header.homepage_url:
                    page = await _safe_get(client, header.homepage_url, headers=_BROWSER_UA)
                    if page and page.status_code == 200:
                        for c_url in _extract_logo_candidates(page.text, header.homepage_url):
                            if c_url not in candidates:
                                candidates.append(c_url)

                # Priority 3: Wikipedia prop=images filtered strictly to logo/seal/emblem filenames
                if len(candidates) < 4:
                    preferred = {"en", "fa", "de", "fr", "it", "es", "nl"}
                    ordered_links = sorted(sitelinks, key=lambda pair: (0 if pair[0] in preferred else 1, pair[0]))
                    for wlang, wtitle in ordered_links[:5]:
                        wiki = await _safe_get(
                            client,
                            f"https://{wlang}.wikipedia.org/w/api.php",
                            params={"action": "query", "titles": wtitle, "prop": "images", "imlimit": 100, "format": "json"},
                            headers=_UA,
                        )
                        if not wiki or wiki.status_code != 200:
                            continue
                        pages = (wiki.json().get("query") or {}).get("pages") or {}
                        matched_files: list[str] = []
                        for p in pages.values():
                            for im in p.get("images", []):
                                t_name = im.get("title", "")
                                if _is_logo_filename(t_name):
                                    matched_files.append(t_name)
                        for ftitle in matched_files[:4]:
                            info = await _safe_get(
                                client,
                                f"https://{wlang}.wikipedia.org/w/api.php",
                                params={"action": "query", "titles": ftitle, "prop": "imageinfo", "iiprop": "url", "iiurlwidth": 320, "format": "json"},
                                headers=_UA,
                            )
                            if info and info.status_code == 200:
                                ipages = (info.json().get("query") or {}).get("pages") or {}
                                for ip in ipages.values():
                                    ii = (ip.get("imageinfo") or [{}])[0]
                                    u = ii.get("thumburl") or ii.get("url") or ""
                                    if u and u not in candidates:
                                        candidates.append(u)

                for cand_url in candidates[:8]:
                    img_resp = await _safe_get(client, cand_url, headers=_UA)
                    if not img_resp or img_resp.status_code != 200:
                        continue
                    raw_bytes = img_resp.content
                    if b"<svg" in raw_bytes[:300].lower():
                        try:
                            import pymupdf
                            sdoc = pymupdf.open(stream=raw_bytes, filetype="svg")
                            spix = sdoc[0].get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=True)
                            raw_bytes = spix.tobytes("png")
                        except Exception:
                            continue
                    if verify_image_bytes(raw_bytes):
                        try:
                            settings.logos_dir.mkdir(parents=True, exist_ok=True)
                            out_path: Path = settings.logos_dir / f"{uni_slug}.png"
                            with Image.open(io.BytesIO(raw_bytes)) as im:
                                rgba = im.convert("RGBA")
                                rgba.thumbnail((320, 320), Image.Resampling.LANCZOS)
                                rgba.save(out_path, format="PNG", optimize=True)
                            header.logo_url = cand_url
                            header.logo_path = str(out_path)
                            header.logo_verified = True
                            break
                        except Exception:
                            continue

                addr, postal, phone, email = await contact_task
                header.address = addr
                header.postal_code = postal
                header.phone = phone
                header.uni_email = email
    except Exception:
        pass
    finally:
        if own_client:
            await client.aclose()

    header.header_details = {
        "official_name": header.official_name,
        "city": header.city,
        "country": header.country,
        "domain": header.official_domain,
        "address": header.address,
        "postal_code": header.postal_code,
        "phone": header.phone,
        "email": header.uni_email,
    }
    return header
