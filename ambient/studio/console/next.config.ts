import { withBotId } from "botid/next/config";
import type { NextConfig } from "next";
import { HOLDER_POLICY } from "./lib/results/frame";

const basePath = process.env.IS_DEMO === "1" ? "/demo" : "";

const nextConfig: NextConfig = {
  ...(basePath
    ? {
        assetPrefix: "/demo-assets",
        basePath,
        redirects: async () => [
          {
            basePath: false,
            destination: basePath,
            permanent: false,
            source: "/",
          },
        ],
      }
    : {}),
  cacheComponents: true,
  devIndicators: false,
  // A results page may hold a frame with an agent's own HTML. That frame may
  // only ever show this site (lib/results/frame.ts).
  headers: async () => [
    {
      headers: [{ key: "Content-Security-Policy", value: HOLDER_POLICY }],
      source: "/r/:id",
    },
  ],
  // Self-contained server build (.next/standalone: server.js + only the
  // node_modules it traces) for the Docker image. No effect on `next dev`.
  output: "standalone",
  env: {
    NEXT_PUBLIC_BASE_PATH: basePath,
  },
  experimental: {
    appNewScrollHandler: true,
    cachedNavigations: true,
    inlineCss: true,
    prefetchInlining: true,
    turbopackFileSystemCacheForDev: true,
  },
  images: {
    remotePatterns: [
      {
        hostname: "avatar.vercel.sh",
      },
      {
        hostname: "*.public.blob.vercel-storage.com",
        protocol: "https",
      },
    ],
  },
  logging: {
    fetches: {
      fullUrl: false,
    },
    incomingRequests: false,
  },
  poweredByHeader: false,
  reactCompiler: true,
};

export default withBotId(nextConfig);
