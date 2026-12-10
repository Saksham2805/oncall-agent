import type { NextConfig } from "next";

// Production: a static export (out/) served by the control-api at "/", same origin as /api.
// Development: `next dev` proxies /api to a control-api reachable at API_URL.
const isDev = process.env.NODE_ENV === "development";

const config: NextConfig = {
  output: isDev ? undefined : "export",
  trailingSlash: true,
  images: { unoptimized: true },
  ...(isDev
    ? {
        skipTrailingSlashRedirect: true,
        async rewrites() {
          const api = process.env.API_URL ?? "http://localhost:8090";
          return [{ source: "/api/:path*", destination: `${api}/api/:path*` }];
        },
      }
    : {}),
};

export default config;
