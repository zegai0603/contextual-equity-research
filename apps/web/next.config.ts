import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  output: "standalone",
  // Switching back to a tab within 30 seconds reuses its last render instead of waiting on every
  // API read again. The data changes once per pass, not by the second, and a reload reads fresh.
  experimental: { staleTimes: { dynamic: 30 } },
  // The paper console lived at /execution before the revamp; keep old bookmarks working.
  async redirects() {
    return [{ source: "/execution", destination: "/positions", permanent: false }];
  },
};

export default nextConfig;
