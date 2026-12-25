export type LinkItem = {
  url: string;
  text: string;
};

/** Links like mailto: and tel: don't open a web page, so there is nothing to check. */
export function isWebLink(link: HTMLAnchorElement): boolean {
  return link.protocol === "http:" || link.protocol === "https:";
}

export function discoverLinks(documentRoot: Document): HTMLAnchorElement[] {
  return Array.from(documentRoot.querySelectorAll<HTMLAnchorElement>("a[href]")).filter(isWebLink);
}

export function buildLinkPayload(links: HTMLAnchorElement[], maxLinks: number): LinkItem[] {
  return links.slice(0, maxLinks).map((link) => ({
    url: link.href,
    text: (link.textContent || "").trim(),
  }));
}
