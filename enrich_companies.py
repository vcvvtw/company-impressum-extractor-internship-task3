import argparse
import json
import logging
import os
import sys
import time
from typing import Optional

import psycopg2
from psycopg2.extras import RealDictCursor
import requests

from impressum import (
    CompanyStatus,
    DEFAULT_HEADERS,
    DeepSeekAPIError,
    classify_extraction_result,
    extract_impressum_with_deepseek,
    extract_visible_text,
    find_impressum_url,
    load_dotenv,
    normalize_url,
    optimize_impressum_text,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("enrich_companies")


def get_db_config() -> dict:
    return {
        "host": os.environ.get("DB_HOST", "localhost"),
        "port": int(os.environ.get("DB_PORT", "5432")),
        "dbname": os.environ.get("DB_NAME", "videos"),
        "user": os.environ.get("DB_USER", "video_user"),
        "password": os.environ.get("DB_PASSWORD", "video_pass"),
        "connect_timeout": int(os.environ.get("DB_CONNECT_TIMEOUT", "10")),
    }


def _fetch_html_playwright(url: str) -> Optional[tuple]:
    """Optional Playwright fallback for JS-rendered or bot-protected pages."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent=DEFAULT_HEADERS["User-Agent"],
                locale="de-DE",
            )
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(1200)
            html = page.content()
            final_url = page.url
            context.close()
            browser.close()
        return html, final_url
    except Exception as exc:
        log.warning("Playwright fallback failed for %s: %s", url, exc)
        return None


def _fetch_html(url: str, timeout: int = 20) -> tuple:
    resp = requests.get(url, headers=DEFAULT_HEADERS, timeout=timeout, allow_redirects=True)
    if resp.status_code in (403, 406, 429):
        pw_res = _fetch_html_playwright(url)
        if pw_res is not None:
            return pw_res
    resp.raise_for_status()
    if not resp.encoding:
        resp.encoding = resp.apparent_encoding or "utf-8"
    return resp.text, resp.url


def _fetch_impressum_url_playwright(home_url: str) -> Optional[str]:
    """Optional fallback when footer links are rendered via client-side JavaScript."""
    pw_res = _fetch_html_playwright(home_url)
    if not pw_res:
        return None
    html, final_url = pw_res
    return find_impressum_url(html, final_url)


def _update_company_status(conn, company_id: int, status: CompanyStatus) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE companies
            SET status = %s,
                updated_at = NOW()
            WHERE id = %s;
            """,
            (int(status), company_id),
        )
    conn.commit()


def _update_company_result(
    conn,
    company_id: int,
    status: CompanyStatus,
    impressum_url: str,
    fields: dict,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE companies
            SET status = %s,
                impressum_url = %s,
                legal_name = %s,
                postal_address = %s,
                handelsregister = %s,
                vat_number = %s,
                phone = %s,
                email = %s,
                responsible_person = %s,
                raw_json = %s::jsonb,
                updated_at = NOW()
            WHERE id = %s;
            """,
            (
                int(status),
                impressum_url,
                fields.get("legal_name"),
                fields.get("postal_address"),
                fields.get("handelsregister"),
                fields.get("vat_number"),
                fields.get("phone"),
                fields.get("email"),
                fields.get("responsible_person"),
                json.dumps(fields.get("raw_json") or {}, ensure_ascii=False),
                company_id,
            ),
        )
    conn.commit()


def enrich_company(conn, row: dict) -> CompanyStatus:
    company_id = row["id"]
    company_name = row["company_name"]
    raw_web = row.get("web")

    home_url = normalize_url(raw_web)
    if not home_url:
        log.info("[%s] Empty web URL -> %s (%d)", company_name, CompanyStatus.NO_WEBSITE.name, CompanyStatus.NO_WEBSITE)
        _update_company_status(conn, company_id, CompanyStatus.NO_WEBSITE)
        return CompanyStatus.NO_WEBSITE

    try:
        home_html, resolved_home_url = _fetch_html(home_url)
    except requests.RequestException as exc:
        log.error("[%s] Failed fetching home page %s: %s -> %s (%d)", company_name, home_url, exc, CompanyStatus.ERROR.name, CompanyStatus.ERROR)
        _update_company_status(conn, company_id, CompanyStatus.ERROR)
        return CompanyStatus.ERROR

    impressum_url = find_impressum_url(home_html, resolved_home_url)
    if not impressum_url:
        impressum_url = _fetch_impressum_url_playwright(resolved_home_url)

    if not impressum_url:
        log.warning(
            "[%s] No Impressum/Imprint link found on %s -> %s (%d)",
            company_name,
            resolved_home_url,
            CompanyStatus.NO_IMPRESSUM_LINK_FOUND.name,
            CompanyStatus.NO_IMPRESSUM_LINK_FOUND,
        )
        _update_company_status(conn, company_id, CompanyStatus.NO_IMPRESSUM_LINK_FOUND)
        return CompanyStatus.NO_IMPRESSUM_LINK_FOUND

    time.sleep(0.5)

    try:
        imp_html, final_impressum_url = _fetch_html(impressum_url)
    except requests.RequestException as exc:
        log.error(
            "[%s] Failed fetching Impressum %s: %s -> %s (%d)",
            company_name,
            impressum_url,
            exc,
            CompanyStatus.ERROR.name,
            CompanyStatus.ERROR,
        )
        _update_company_status(conn, company_id, CompanyStatus.ERROR)
        return CompanyStatus.ERROR

    visible_text = extract_visible_text(imp_html)
    optimized_text, stats = optimize_impressum_text(visible_text)
    log.info(
        "[%s] Token optimization (%s): chars %d -> %d, est. tokens %d -> %d",
        company_name,
        final_impressum_url,
        stats["chars_before"],
        stats["chars_after"],
        stats["tokens_before"],
        stats["tokens_after"],
    )

    try:
        parsed_json = extract_impressum_with_deepseek(optimized_text)
    except DeepSeekAPIError as exc:
        log.error("[%s] DeepSeek error: %s -> %s (%d)", company_name, exc, CompanyStatus.ERROR.name, CompanyStatus.ERROR)
        _update_company_status(conn, company_id, CompanyStatus.ERROR)
        return CompanyStatus.ERROR

    status, fields = classify_extraction_result(parsed_json, fallback_company_name=company_name)
    _update_company_result(conn, company_id, status, final_impressum_url, fields)
    log.info("[%s] Saved status=%s (%d) from %s", company_name, status.name, int(status), final_impressum_url)
    return status


def select_companies(conn, company: Optional[str], limit: Optional[int], status: Optional[int]) -> list:
    clauses = []
    params = []

    if company:
        clauses.append("company_name = %s")
        params.append(company)
    elif status is not None:
        clauses.append("status = %s")
        params.append(status)
    else:
        clauses.append("(status IS NULL OR status <> %s)")
        params.append(int(CompanyStatus.OK))

    sql = "SELECT * FROM companies"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id ASC"
    if limit is not None and limit > 0:
        sql += " LIMIT %s"
        params.append(limit)
    sql += ";"

    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, tuple(params))
        return cur.fetchall()


def main():
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

    parser = argparse.ArgumentParser(description="Enrich PostgreSQL companies with DeepSeek Impressum extraction.")
    parser.add_argument("--company", type=str, default=None, help="Process only this company_name.")
    parser.add_argument("--limit", type=int, default=None, help="Process at most N companies.")
    parser.add_argument("--status", type=int, default=None, help="Process only rows with this status code.")
    args = parser.parse_args()

    conn = psycopg2.connect(**get_db_config())
    try:
        rows = select_companies(conn, company=args.company, limit=args.limit, status=args.status)
        if not rows:
            log.info("No matching companies to process.")
            return

        log.info("Processing %d company record(s)...", len(rows))
        for row in rows:
            enrich_company(conn, dict(row))
            time.sleep(0.5)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
