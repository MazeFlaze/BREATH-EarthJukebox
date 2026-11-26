"use client";

import React, { useEffect } from "react";
import Link from "next/link";

export default function GlobalRouteError({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  useEffect(() => {
    console.error("[BREATHE] Route error boundary caught error:", error);
  }, [error]);

  return (
    <div className="b-page">
      <div className="b-container" style={{ padding: "72px 0", maxWidth: 640 }}>
        <div
          style={{
            border: "1px solid var(--line)",
            background: "var(--paper)",
            borderRadius: 16,
            padding: "28px 24px",
            display: "grid",
            gap: 14,
          }}
          role="alert"
        >
          <span className="b-card-kicker">WORKSPACE RECOVERY</span>
          <h1 style={{ fontSize: 32, margin: 0 }}>Something interrupted the atmospheric view</h1>
          <p className="b-muted" style={{ fontSize: 13, lineHeight: 1.6, margin: 0 }}>
            {error?.message || "An unexpected client error occurred while rendering this view."}
          </p>
          <div style={{ display: "flex", gap: 10, flexWrap: "wrap", marginTop: 6 }}>
            <button type="button" className="b-button b-button-primary" onClick={() => reset()}>
              Retry view
            </button>
            <Link href="/explore" className="b-button b-button-secondary">
              Return to Earth Explorer
            </Link>
          </div>
        </div>
      </div>
    </div>
  );
}
