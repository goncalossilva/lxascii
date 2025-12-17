#!/usr/bin/env python3
"""
Static site crawler for archiving Framer websites.

Crawls a website using a headless browser (Playwright) to ensure JavaScript-rendered
content is captured. Downloads all assets and rewrites links for local serving.
"""

import asyncio
import hashlib
import mimetypes
import re
from collections.abc import Set
from pathlib import Path
from urllib.parse import urljoin, urlparse

from playwright.async_api import async_playwright, Page, Response


class SiteCrawler:
    """Crawls a website and saves it as static HTML files."""

    def __init__(
        self,
        base_url: str,
        output_dir: Path,
        *,
        concurrency: int = 3,
        delay: float = 0.5,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.parsed_base = urlparse(self.base_url)
        self.target_domain = self.parsed_base.netloc
        self.output_dir = output_dir
        self.concurrency = concurrency
        self.delay = delay

        # Track state
        self.visited_urls: set[str] = set()
        self.queued_urls: set[str] = set()
        self.downloaded_assets: dict[str, str] = {}  # url -> local path
        self.failed_urls: set[str] = set()

        # Semaphore for concurrency control
        self.semaphore = asyncio.Semaphore(concurrency)

    def is_same_domain(self, url: str) -> bool:
        """Check if URL is on the exact target domain (not subdomains)."""
        parsed = urlparse(url)
        return parsed.netloc == self.target_domain

    def normalize_url(self, url: str) -> str:
        """Normalize URL by removing fragments and trailing slashes."""
        parsed = urlparse(url)
        # Remove fragment, keep everything else
        normalized = parsed._replace(fragment="")
        result = normalized.geturl().rstrip("/")
        # Ensure we have at least the base path
        if result == f"{parsed.scheme}://{parsed.netloc}":
            result += "/"
        return result

    def url_to_filepath(self, url: str, *, is_page: bool = True) -> Path:
        """Convert URL to local file path."""
        parsed = urlparse(url)
        path = parsed.path.strip("/")

        if is_page:
            # For pages, create index.html in a directory
            if not path:
                return self.output_dir / "index.html"
            # Check if path already has an extension
            if "." in Path(path).name:
                return self.output_dir / path
            return self.output_dir / path / "index.html"
        else:
            # For assets, preserve the path structure
            if not path:
                path = "index"
            return self.output_dir / "_assets" / path

    def get_asset_path(self, asset_url: str, content_type: str | None = None) -> Path:
        """Get local path for an asset, using hash for external assets."""
        parsed = urlparse(asset_url)

        if self.is_same_domain(asset_url):
            # Same domain: preserve path structure
            path = parsed.path.strip("/")
            if not path:
                path = "asset"
            return self.output_dir / path
        else:
            # External domain: use hash-based naming in _external
            url_hash = hashlib.md5(asset_url.encode()).hexdigest()[:12]  # noqa: S324
            ext = Path(parsed.path).suffix
            if not ext and content_type:
                ext = mimetypes.guess_extension(content_type.split(";")[0]) or ""
            filename = f"{parsed.netloc}_{url_hash}{ext}"
            return self.output_dir / "_external" / filename

    async def download_asset(self, url: str, response: Response) -> str | None:
        """Download an asset and return its local path relative to output dir."""
        if url in self.downloaded_assets:
            return self.downloaded_assets[url]

        try:
            content_type = response.headers.get("content-type", "")
            body = await response.body()

            local_path = self.get_asset_path(url, content_type)
            local_path.parent.mkdir(parents=True, exist_ok=True)
            local_path.write_bytes(body)

            # Store relative path from output dir
            rel_path = local_path.relative_to(self.output_dir)
            self.downloaded_assets[url] = "/" + str(rel_path)
            return self.downloaded_assets[url]
        except Exception as e:
            print(f"  Failed to download asset {url}: {e}")
            return None

    def extract_links(self, html: str, current_url: str) -> Set[str]:
        """Extract all links from HTML content."""
        links = set()

        # Find href and src attributes
        patterns = [
            r'href=["\']([^"\']+)["\']',
            r'src=["\']([^"\']+)["\']',
        ]

        for pattern in patterns:
            for match in re.finditer(pattern, html, re.IGNORECASE):
                link = match.group(1)
                # Skip javascript:, mailto:, tel:, data:, etc.
                if re.match(r"^(javascript|mailto|tel|data|#):", link, re.IGNORECASE):
                    continue
                # Convert relative URLs to absolute
                absolute_url = urljoin(current_url, link)
                # Only include same-domain links for crawling
                if self.is_same_domain(absolute_url):
                    links.add(self.normalize_url(absolute_url))

        return links

    def rewrite_html(self, html: str, page_url: str) -> str:
        """Rewrite HTML to use local asset paths."""
        page_path = self.url_to_filepath(page_url)
        page_dir = page_path.parent

        def replace_url(match: re.Match) -> str:
            attr = match.group(1)  # href or src
            quote = match.group(2)  # quote character
            url = match.group(3)  # the URL

            # Skip special URLs
            if re.match(r"^(javascript|mailto|tel|data|#):", url, re.IGNORECASE):
                return match.group(0)

            absolute_url = urljoin(page_url, url)
            parsed = urlparse(absolute_url)

            # Check if this is an asset we downloaded
            if absolute_url in self.downloaded_assets:
                local_path = self.downloaded_assets[absolute_url]
                return f'{attr}={quote}{local_path}{quote}'

            # For same-domain page links, convert to relative paths
            if self.is_same_domain(absolute_url):
                # For page links (no extension or .html), create relative path
                path = parsed.path.rstrip("/")
                if not path:
                    path = "/"

                # Calculate relative path from current page to target
                target_path = self.url_to_filepath(absolute_url)
                try:
                    rel_path = target_path.relative_to(self.output_dir)
                    # Make it root-relative for simplicity
                    new_url = "/" + str(rel_path.parent) if rel_path.name == "index.html" else "/" + str(rel_path)
                    new_url = new_url.replace("\\", "/")
                    if new_url == "/.":
                        new_url = "/"
                    return f'{attr}={quote}{new_url}{quote}'
                except ValueError:
                    pass

            # Keep external URLs as-is
            return match.group(0)

        # Replace URLs in href and src attributes
        pattern = r'(href|src)=(["\'])([^"\']+)\2'
        html = re.sub(pattern, replace_url, html, flags=re.IGNORECASE)

        return html

    async def crawl_page(self, url: str, page: Page) -> None:
        """Crawl a single page."""
        async with self.semaphore:
            if url in self.visited_urls:
                return

            self.visited_urls.add(url)
            print(f"Crawling: {url}")

            try:
                # Collect assets as they load
                assets_to_download: list[tuple[str, Response]] = []

                async def handle_response(response: Response) -> None:
                    req_url = response.url
                    content_type = response.headers.get("content-type", "")

                    # Download CSS, JS, images, fonts
                    if response.ok and any(
                        t in content_type
                        for t in [
                            "css",
                            "javascript",
                            "image",
                            "font",
                            "woff",
                            "svg",
                            "ico",
                        ]
                    ):
                        assets_to_download.append((req_url, response))

                page.on("response", handle_response)

                # Navigate to the page
                response = await page.goto(url, wait_until="networkidle", timeout=30000)

                if not response or not response.ok:
                    print(f"  Failed to load: {url} (status: {response.status if response else 'no response'})")
                    self.failed_urls.add(url)
                    return

                # Wait a bit for any lazy-loaded content
                await asyncio.sleep(self.delay)

                # Download collected assets
                for asset_url, asset_response in assets_to_download:
                    await self.download_asset(asset_url, asset_response)

                # Get the rendered HTML
                html = await page.content()

                # Extract links for further crawling
                new_links = self.extract_links(html, url)
                for link in new_links:
                    if link not in self.visited_urls and link not in self.queued_urls:
                        self.queued_urls.add(link)

                # Rewrite HTML with local paths
                html = self.rewrite_html(html, url)

                # Save the HTML file
                filepath = self.url_to_filepath(url)
                filepath.parent.mkdir(parents=True, exist_ok=True)
                filepath.write_text(html, encoding="utf-8")
                print(f"  Saved: {filepath.relative_to(self.output_dir)}")

            except Exception as e:
                print(f"  Error crawling {url}: {e}")
                self.failed_urls.add(url)

    async def crawl(self) -> None:
        """Main crawl loop."""
        print(f"Starting crawl of {self.base_url}")
        print(f"Output directory: {self.output_dir}")
        print(f"Target domain: {self.target_domain}")
        print()

        # Clean output directory
        if self.output_dir.exists():
            import shutil
            shutil.rmtree(self.output_dir)
        self.output_dir.mkdir(parents=True)

        async with async_playwright() as p:
            browser = await p.chromium.launch()
            context = await browser.new_context(
                viewport={"width": 1920, "height": 1080},
                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            )

            # Start with the base URL
            self.queued_urls.add(self.base_url + "/")

            while self.queued_urls:
                # Get batch of URLs to process
                batch = list(self.queued_urls)[:self.concurrency]
                for url in batch:
                    self.queued_urls.discard(url)

                # Create pages and crawl concurrently
                pages = [await context.new_page() for _ in batch]
                try:
                    await asyncio.gather(
                        *[self.crawl_page(url, page) for url, page in zip(batch, pages, strict=True)]
                    )
                finally:
                    for page in pages:
                        await page.close()

            await browser.close()

        print()
        print("=" * 50)
        print(f"Crawl complete!")
        print(f"  Pages crawled: {len(self.visited_urls)}")
        print(f"  Assets downloaded: {len(self.downloaded_assets)}")
        if self.failed_urls:
            print(f"  Failed URLs: {len(self.failed_urls)}")
            for url in sorted(self.failed_urls):
                print(f"    - {url}")


async def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Crawl a website and save as static HTML")
    parser.add_argument(
        "url",
        nargs="?",
        default="https://lisbonai.xyz",
        help="Base URL to crawl (default: https://lisbonai.xyz)",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("site"),
        help="Output directory (default: site)",
    )
    parser.add_argument(
        "-c",
        "--concurrency",
        type=int,
        default=3,
        help="Number of concurrent pages (default: 3)",
    )
    parser.add_argument(
        "-d",
        "--delay",
        type=float,
        default=0.5,
        help="Delay between requests in seconds (default: 0.5)",
    )

    args = parser.parse_args()

    crawler = SiteCrawler(
        base_url=args.url,
        output_dir=args.output.resolve(),
        concurrency=args.concurrency,
        delay=args.delay,
    )

    await crawler.crawl()


if __name__ == "__main__":
    asyncio.run(main())
