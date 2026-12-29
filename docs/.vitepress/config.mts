import { defineConfig, type HeadConfig } from "vitepress";
import { useSidebar } from "vitepress-openapi";
import spec from "../src/openapi.json";

// https://vitepress.dev/reference/site-config
const siteUrl = "https://anibridge-docs.zacklack.de";
const githubUrl = "https://github.com/zzackllack/AniBridge";
const apiSidebar = useSidebar({
  spec,
  linkPrefix: "/api/operations/",
  defaultTag: "General",
});
const apiOperationGroups = apiSidebar
  .generateSidebarGroups({
    linkPrefix: "/api/operations/",
  })
  .map((group) => ({
    ...group,
    collapsed: false,
  }));

function humanizePathSegment(segment: string): string {
  return segment
    .replace(/[-_]+/g, " ")
    .replace(/\b\w/g, (match) => match.toUpperCase());
}

export default defineConfig({
  head: [
    [
      "link",
      {
        rel: "icon",
        type: "image/png",
        href: "/favicon-96x96.png",
        sizes: "96x96",
      },
    ],
    ["link", { rel: "icon", type: "image/svg+xml", href: "/favicon.svg" }],
    ["link", { rel: "icon", type: "image/x-icon", href: "/favicon.ico" }],
    ["link", { rel: "shortcut icon", href: "/favicon.ico" }],
    // Explicit app/site names help Google use subdomain branding + favicon
    ["meta", { name: "application-name", content: "AniBridge Docs" }],
    ["meta", { name: "apple-mobile-web-app-title", content: "AniBridge Docs" }],
    [
      "link",
      {
        rel: "apple-touch-icon",
        sizes: "180x180",
        href: "/apple-touch-icon.png",
      },
    ],
    ["link", { rel: "manifest", href: "/site.webmanifest" }],
    [
      "script",
      {
        defer: "",
        src: "https://umami-analytics.zacklack.de/script.js",
        "data-website-id": "9694e5ab-5398-43e4-9a46-37d135bf7536",
      },
    ],
    // Use 6‑digit hex for broader UA compatibility
    ["meta", { name: "theme-color", content: "#092e3f" }],
    [
      "meta",
      {
        name: "robots",
        content:
          "index, follow, max-snippet:-1, max-image-preview:large, max-video-preview:-1",
      },
    ],
    [
      "meta",
      {
        name: "googlebot",
        content:
          "index, follow, max-snippet:-1, max-image-preview:large, max-video-preview:-1",
      },
    ],
    ["meta", { name: "twitter:card", content: "summary_large_image" }],
    ["meta", { name: "twitter:site", content: "@zzackllack" }],
    ["meta", { property: "og:type", content: "website" }],
    ["meta", { property: "og:site_name", content: "AniBridge Docs" }],
    ["meta", { property: "og:locale", content: "en_US" }],
    ["meta", { property: "og:image", content: `${siteUrl}/logo.png` }],
    // Structured data: signal this subdomain as its own WebSite entity
    [
      "script",
      {
        type: "application/ld+json",
      },
      JSON.stringify({
        "@context": "https://schema.org",
        "@type": "WebSite",
        name: "AniBridge Docs",
        alternateName: "AniBridge Documentation",
        url: `${siteUrl}/`,
        inLanguage: "en",
      }),
    ],
  ],
  srcDir: "src",
  markdown: {
    config: (md) => {
      // Render ```mermaid fences as raw Mermaid blocks that are hydrated
      // client-side from the custom theme hook.
      const defaultFence = md.renderer.rules.fence;
      md.renderer.rules.fence = (tokens, idx, options, env, self) => {
        const token = tokens[idx];
        const info = (token.info || "").trim().split(/\s+/)[0]?.toLowerCase();
        if (info === "mermaid") {
          const graph = md.utils.escapeHtml(token.content.trim());
          return `<pre class="mermaid">${graph}</pre>\n`;
        }
        if (defaultFence) return defaultFence(tokens, idx, options, env, self);
        return self.renderToken(tokens, idx, options);
      };
    },
  },

  title: "AniBridge Docs",
  description:
    "AniBridge documentation for a FastAPI bridge that exposes Torznab and qBittorrent-compatible APIs for anime automation with Prowlarr, Sonarr, and supported providers.",
  titleTemplate: ":title | AniBridge Docs for Anime Automation",
  lastUpdated: true,
  ignoreDeadLinks: true,
  cleanUrls: true,
  sitemap: {
    hostname: siteUrl,
  },
  vite: {
    // Needed for ESM-only deps that may be used in VitePress config helpers.
    ssr: {
      noExternal: ["vitepress-openapi"],
    },
    optimizeDeps: {
      include: ["vitepress-openapi/client"],
    },
  },
  transformHead: ({ page, pageData, siteConfig, title, description }) => {
    const normalizedPage = page.replace(/^\//, "");
    const pagePath = normalizedPage
      .replace(/(^|\/)index\.md$/, "$1")
      .replace(/\.md$/, "")
      .replace(/\/+$/, "");
    const pathname = pagePath ? `/${pagePath}` : "/";
    const url = new URL(pathname, siteUrl).toString();
    const pageTitle = title || siteConfig.site.title || "AniBridge Docs";
    const pageDescription =
      description || siteConfig.site.description || "AniBridge documentation";
    const lastUpdated = pageData.lastUpdated;
    const isHomePage = pathname === "/";
    // Build breadcrumb list from path parts
    const path = url.replace(siteUrl, "");
    const parts = path.split("/").filter(Boolean);
    const breadcrumbItems = parts.map((p, i) => ({
      "@type": "ListItem",
      position: i + 1,
      name: humanizePathSegment(p),
      item: `${siteUrl}/${parts.slice(0, i + 1).join("/")}`,
    }));
    const pageSchema = isHomePage
      ? {
          "@context": "https://schema.org",
          "@type": "SoftwareApplication",
          name: "AniBridge",
          applicationCategory: "DeveloperApplication",
          operatingSystem: "Docker, Linux",
          description: pageDescription,
          url,
          downloadUrl: githubUrl,
          offers: {
            "@type": "Offer",
            price: "0",
            priceCurrency: "USD",
          },
          publisher: {
            "@type": "Organization",
            name: "AniBridge",
            url: siteUrl,
          },
        }
      : {
          "@context": "https://schema.org",
          "@type": "TechArticle",
          headline: pageData.title || siteConfig.site.title || "AniBridge Docs",
          description: pageDescription,
          inLanguage: "en",
          url,
          dateModified: lastUpdated
            ? new Date(lastUpdated).toISOString()
            : undefined,
          mainEntityOfPage: url,
          isPartOf: {
            "@type": "WebSite",
            name: "AniBridge Docs",
            url: `${siteUrl}/`,
          },
          publisher: {
            "@type": "Organization",
            name: "AniBridge",
            url: siteUrl,
            logo: {
              "@type": "ImageObject",
              url: `${siteUrl}/favicon.svg`,
            },
          },
        };
    const tags: HeadConfig[] = [
      ["link", { rel: "canonical", href: url }],
      ["link", { rel: "alternate", hreflang: "en", href: url }],
      ["link", { rel: "alternate", hreflang: "x-default", href: url }],
      ["meta", { property: "og:url", content: url }],
      ["meta", { property: "og:title", content: pageTitle }],
      ["meta", { property: "og:description", content: pageDescription }],
      ["meta", { property: "og:image:alt", content: "AniBridge logo" }],
      ["meta", { name: "twitter:title", content: pageTitle }],
      ["meta", { name: "twitter:description", content: pageDescription }],
      ["meta", { name: "author", content: "AniBridge contributors" }],
      // Page-level structured data: TechArticle + Breadcrumbs
      [
        "script",
        { type: "application/ld+json" },
        JSON.stringify(pageSchema),
      ],
      [
        "script",
        { type: "application/ld+json" },
        JSON.stringify({
          "@context": "https://schema.org",
          "@type": "BreadcrumbList",
          itemListElement: breadcrumbItems.length
            ? breadcrumbItems
            : [
                {
                  "@type": "ListItem",
                  position: 1,
                  name: "Home",
                  item: `${siteUrl}/`,
                },
              ],
        }),
      ],
    ];
    return tags;
  },
  transformPageData: (pageData) => {
    if (!pageData.relativePath.startsWith("api/operations/")) return;
    const params = pageData.params as
      | { pageTitle?: string; pageDescription?: string }
      | undefined;
    if (!params) return;
    const update: Partial<typeof pageData> = {};
    if (params.pageTitle) update.title = params.pageTitle;
    if (params.pageDescription) update.description = params.pageDescription;
    return update;
  },
  themeConfig: {
    // https://vitepress.dev/reference/default-theme-config
    // Use a lightweight vector for header logo to improve LCP
    logo: {
      src: "/favicon.svg",
      alt: "AniBridge Docs home",
    },
    siteTitle: "AniBridge",
    notFound: {
      title: "Page Not Found",
      quote:
        "The requested documentation page does not exist or has moved. Use the guide, API, integrations, or developer sections below to continue browsing AniBridge docs.",
      link: "/guide/overview",
      linkLabel: "Go to the AniBridge guide overview",
    },
    nav: [
      { text: "Guide", link: "/guide/overview" },
      { text: "API", link: "/api/overview" },
      { text: "Integrations", link: "/integrations" },
      { text: "Developer", link: "/developer/architecture" },
      { text: "Legal", link: "/legal" },
      {
        text: "Changelog",
        link: "https://github.com/zzackllack/AniBridge/releases",
      },
    ],
    sidebar: {
      "/guide/": [
        {
          text: "Getting Started",
          items: [
            { text: "Overview", link: "/guide/overview" },
            { text: "Quickstart", link: "/guide/quickstart" },
            { text: "Self-host v3 preview", link: "/guide/household" },
            { text: "Configuration", link: "/guide/configuration" },
            {
              text: "Catalog Query Mode (Advanced)",
              link: "/guide/catalog-query",
            },
            { text: "Networking & VPN", link: "/guide/networking" },
            { text: "Running", link: "/guide/running" },
            { text: "Troubleshooting", link: "/guide/troubleshooting" },
            { text: "FAQ", link: "/guide/faq" },
          ],
        },
      ],
      "/api/": [
        {
          text: "API Reference",
          items: [
            { text: "Overview", link: "/api/overview" },
            { text: "Torznab", link: "/api/torznab" },
            { text: "qBittorrent Shim", link: "/api/qbittorrent" },
            { text: "Jobs & Events", link: "/api/jobs" },
            { text: "STRM Proxy", link: "/api/strm-proxy" },
            { text: "Environment", link: "/api/environment" },
            { text: "Data Model", link: "/api/data-model" },
          ],
        },
        {
          text: "Operations",
          items: apiOperationGroups,
          collapsed: false,
        },
      ],
      "/integrations/": [
        {
          text: "Overview",
          items: [{ text: "Integrations Overview", link: "/integrations" }],
        },
        {
          text: "Clients",
          items: [
            { text: "Prowlarr", link: "/integrations/clients/prowlarr" },
            { text: "Sonarr", link: "/integrations/clients/sonarr" },
            { text: "Radarr", link: "/integrations/clients/radarr" },
          ],
        },
        {
          text: "Providers",
          items: [
            { text: "AniWorld", link: "/integrations/providers/aniworld" },
            { text: "S.to", link: "/integrations/providers/sto" },
            { text: "Megakino", link: "/integrations/providers/megakino" },
            { text: "Filmo (Movies)", link: "/integrations/providers/filmo" },
          ],
        },
      ],
      "/developer/": [
        {
          text: "Developer Guide",
          items: [
            { text: "Architecture Deep Dive", link: "/developer/architecture" },
            { text: "Running Locally", link: "/developer/running" },
            { text: "Testing", link: "/developer/testing" },
            { text: "Contributing", link: "/developer/contributing" },
            { text: "Logging", link: "/developer/logging" },
            { text: "Testing with cURL", link: "/developer/testing-with-curl" },
          ],
        },
      ],
      "/legal": [
        {
          text: "Legal and Compliance",
          items: [
            { text: "Overview", link: "/legal" },
            { text: "Legal Notice", link: "/legal/legal-notice" },
            { text: "Acceptable Use", link: "/legal/acceptable-use" },
            { text: "DMCA Contact", link: "/legal/dmca" },
            {
              text: "Rights-Holder Notice",
              link: "/legal/rights-holder-notice",
            },
            {
              text: "Contributor IP Rules",
              link: "/legal/contributor-ip",
            },
          ],
        },
      ],
    },
    search: { provider: "local" },
    socialLinks: [
      { icon: "github", link: "https://github.com/zzackllack/AniBridge" },
    ],
    editLink: {
      pattern:
        "https://github.com/zzackllack/AniBridge/edit/v3/docs/src/:path",
      text: "Edit this page on GitHub",
    },
    lastUpdated: { text: "Updated at" },
    footer: {
      message: "Released under the BSD 3 Clause License.",
      copyright: "Copyright © 2025–present AniBridge contributors",
    },
  },
});
