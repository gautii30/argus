import type { NextConfig } from "next";

// Build-time only. When set (for example http://api:8000 in the EC2 compose stack), the dashboard
// proxies /api/* to the API on the server side, so the browser makes same-origin calls only and the
// API needs no CORS origin. Build with NEXT_PUBLIC_ARGUS_API_URL=/api in that case.
const internalApiUrl = process.env.ARGUS_INTERNAL_API_URL;

const nextConfig: NextConfig = {
  output: "standalone",
  turbopack: {
    root: process.cwd(),
  },
  async rewrites() {
    return internalApiUrl ? [{ source: "/api/:path*", destination: `${internalApiUrl}/:path*` }] : [];
  },
};

export default nextConfig;
